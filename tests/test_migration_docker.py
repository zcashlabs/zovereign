#!/usr/bin/env python3
"""Offline copy and rollback rehearsal with disposable Docker volumes and tiny files.

Use a local candidate image. Neither node is started. This tests mount handling
and the journal, not native RocksDB conversion or chain synchronization.
"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import uuid


@unittest.skipUnless(os.environ.get("ZOVEREIGN_MIGRATION_IMAGE"), "requires a local candidate image")
class Migration(unittest.TestCase):
    def test_nested_volume_copy_and_rollback(self):
        self.rehearse(missing=False)

    def test_missing_image_recovery_with_real_mounts(self):
        self.rehearse(missing=True)

    def rehearse(self, missing):
        context = os.environ.get("ZOVEREIGN_DOCKER_CONTEXT") or subprocess.check_output(
            ["docker", "context", "show"], text=True).strip()
        target = os.environ["ZOVEREIGN_MIGRATION_IMAGE"]
        cli = os.environ.get("ZOVEREIGN_TEST_BINARY") or Path(__file__).parents[1] / "target/debug/zovereign"
        self.assertTrue(Path(cli).is_file())
        name = "zv-migrate-" + uuid.uuid4().hex[:12]
        label = "io.zovereign.migration-test=" + name
        src, index, dest = [name + suffix for suffix in ("-src", "-index", "-dest")]
        old_image = name + ":metadata"

        def docker(*args, data=None):
            return subprocess.check_output(["docker", "--context", context, *args],
                                           input=data, text=True, timeout=120).strip()

        def clean(kind, item):
            selector = "io.zovereign.fixture-image=" + name if kind == "image" else label
            flags = ["-q"] if kind == "volume" else ["-aq", "--no-trunc"]
            ids = docker(kind, "ls", *flags, "--filter", "label="+selector).split()
            if item in ids:
                docker(kind, "rm", item)

        with tempfile.TemporaryDirectory() as config:
            env = os.environ.copy()
            def run(*args, data=None):
                return json.loads(subprocess.check_output([cli, "--context", context, "--config-dir", config,
                                  "--json", *args], text=True, input=data, timeout=180, env=env))

            image = docker("image", "inspect", "--format", "{{.Id}}", target)
            self.assertRegex(target, r"^[a-zA-Z0-9._/:-]+$")
            docker("build", "--network=none", "--label", "io.zovereign.fixture-image=" + name, "-t", old_image, "-",
                   data=f"FROM {target}\nENV ZAKURA_VERSION=1.9.0 ZAKURA_DB_MAJOR=32 ZTREAMER_VERSION=v0.2.0\n")
            base_id = docker("image", "inspect", "--format", "{{.Id}}", old_image)
            self.addCleanup(clean, "image", base_id)
            if missing:
                # Only the lookup of the derived image ID fails. Docker still
                # owns the containers, profiles, volume mounts and copy operation.
                derived = name + ":derived"
                docker("build", "--network=none", "-t", derived, "-",
                       data=f"FROM {old_image}\nLABEL io.zovereign.qa=derived\n")
                old_image = derived
                derived_id = docker("image", "inspect", "--format", "{{.Id}}", derived)
                self.assertNotEqual(base_id, derived_id)
                self.addCleanup(clean, "image", derived_id)
                wrapper = Path(config) / "docker-test"
                wrapper.write_text("""#!/bin/sh
if [ "$3" = image ] && [ "$4" = inspect ] && [ "$5" = "$HIDE_ID" ]; then
    echo "Error response from daemon: No such image: $5" >&2
    exit 1
fi
exec docker "$@"
""")
                wrapper.chmod(0o700)
                env.update(ZOVEREIGN_DOCKER=str(wrapper), HIDE_ID=derived_id)
            for volume in (src, index, dest):
                docker("volume", "create", "--label", label, volume)
                self.addCleanup(clean, "volume", volume)
            root = f"type=volume,src={src},dst=/data"
            docker("run", "--rm", "--network", "none", "--mount", root, "--mount",
                   f"type=volume,src={index},dst=/index", "--entrypoint", "python3", image, "-c", """
import json
from pathlib import Path
node = Path('/data/zakura')
db = node / 'state/v32/mainnet'
jar = db / 'static_files/static_file_transactions_1_499999'
jar.parent.mkdir(parents=True)
for ext in ('', '.conf', '.blk', '.sum', '.off'):
    jar.with_suffix(ext).write_text('test')
for name, text in [('CURRENT', 'MANIFEST-000001'), ('MANIFEST-000001','data'), ('IDENTITY','test'), ('version','32.0.0')]:
    (db / name).write_text(text)
(node / '.bootstrap.json').write_text(json.dumps(dict(network='mainnet', db_major=30, snapshot_kind='archive',
    sha256='a'*64, size=1, url='https://example.invalid/original')))
Path('/data/.stack.lock').touch()
Path('/data/ztreamer-index').mkdir()
Path('/index/ztreamer-index').mkdir()
Path('/index/ztreamer-index/data.mdb').write_text('nested index')
""")
            old = docker("create", "--name", name, "--label", label, "--mount", root, "--mount",
                         f"type=volume,src={index},dst=/data/ztreamer-index,volume-subpath=ztreamer-index,volume-nocopy",
                         old_image)
            self.addCleanup(clean, "container", old)
            run("adopt", "--container", name, "--yes")
            args = ["migrate", "--volume", dest, "--image", image]
            if missing:
                self.assertFalse(run("update", "--check", "--image", image, "--local-image")["current_image_available"])
                args += ["--source-template", base_id]
            report = run(*args, "--check")
            self.assertEqual(report["source_image_available"], not missing)
            self.assertTrue(report["can_migrate"], report)
            self.assertTrue(report["sufficient_space"], report)
            self.assertEqual(report["snapshot_format"], 30)
            self.assertTrue(run(*args, data="migrate\n")["updated"])
            new = docker("container", "inspect", "--format", "{{.Id}}", name)
            self.addCleanup(clean, "container", new)
            self.assertNotEqual(new, old)
            self.assertEqual(docker("run", "--rm", "--network", "none", "--mount",
                f"type=volume,src={dest},dst=/data,readonly", "--entrypoint", "cat", image,
                "/data/ztreamer-index/data.mdb"), "nested index")
            self.assertTrue(run("repair", "--action", "rollback", "--yes")["rolled_back"])
            self.assertEqual(docker("container", "inspect", "--format", "{{.Id}}", name), old)
            self.assertEqual(json.loads((Path(config)/"installation.json").read_text())["volume"], src)


if __name__ == "__main__":
    unittest.main()
