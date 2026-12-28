"""CLI workflow tests using a fake Docker engine, not mocked application methods."""
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from cli_test_support import monitor_environment

ROOT=Path(__file__).parents[1]
BINARY=Path(os.environ.get('ZOVEREIGN_TEST_BINARY',ROOT/'target/debug/zovereign'))
ENV=['ZAKURA_VERSION=1.11.0','ZAKURA_DB_MAJOR=35','ZTREAMER_VERSION=v0.4.5','DATA_DIR=/data']
IMAGE={'Id':'sha256:old','Config':{'Env':ENV,'Entrypoint':['/usr/bin/tini','--','python3','/opt/zovereign/stack.py'],'Cmd':['run']}}
CONTAINER={'Id':'original','Name':'/zovereign','Image':'sha256:old','Config':IMAGE['Config'],'Mounts':[{'Type':'volume','Name':'zovereign-data','Destination':'/data','RW':True}], 'HostConfig':{'NetworkMode':'bridge','RestartPolicy':{'Name':'unless-stopped','MaximumRetryCount':0},'PortBindings':{'9067/tcp':[{'HostIp':'127.0.0.1','HostPort':'9067'}]}},'State':{'Running':True,'Status':'running','Health':{'Status':'healthy'}}}
class Workflows(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.path=self.root/'docker.json'
        new=copy.deepcopy(IMAGE);new['Id']='sha256:new'
        self.path.write_text(json.dumps({'images':{'sha256:old':IMAGE,'sha256:new':new,'candidate':new},'containers':{'original':CONTAINER},'template':CONTAINER}))
        self.env={**os.environ,'ZOVEREIGN_DOCKER':str(ROOT/'tests/fake_docker.py'),'FAKE_DOCKER_STATE':str(self.path)}
        self.cli('adopt','--yes')
    def tearDown(self): self.tmp.cleanup()
    def cli(self,*args,ok=True):
        r=subprocess.run([str(BINARY),'--config-dir',str(self.root/'config'),'--json',*args],env=self.env,text=True,capture_output=True)
        if ok:self.assertEqual(r.returncode,0,r.stdout+r.stderr)
        else:self.assertNotEqual(r.returncode,0,r.stdout+r.stderr)
        return r
    def human(self, *args, ok=True):
        result = subprocess.run([str(BINARY), '--config-dir', str(self.root / 'config'), *args],
                                env=self.env, stdin=subprocess.DEVNULL, text=True, capture_output=True)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result
    def flat(self, text):
        return ' '.join(text.replace('│', ' ').split())
    def state(self):return json.loads(self.path.read_text())
    def save(self,s):self.path.write_text(json.dumps(s))
    def fresh_setup(self):
        import shutil
        config = self.root / 'config'
        if config.exists():
            shutil.rmtree(config)
        s=self.state();s['containers']={};s['calls']=[];self.save(s)
    def test_testnet_isolated_and_mainnet_cannot_be_adopted(self):
        before = (self.root / "config/installation.json").read_bytes()
        self.cli("--testnet", "adopt", "--container", "zovereign", "--yes", ok=False)
        self.cli("--testnet", "up", "--image", "candidate", "--local-image", "--yes")
        config = json.loads((self.root / "config/testnet/installation.json").read_text())
        self.assertEqual(config["volume"], "zovereign-testnet-data")
        self.assertEqual(config["container"], "zovereign-testnet")
        args = next(c for c in self.state()["calls"] if c[0] == "create")
        for value in ("ZOVEREIGN_NETWORK=testnet", "18233:8233", "127.0.0.1:19067:9067"):
            self.assertIn(value, args)
        self.assertEqual(before, (self.root / "config/installation.json").read_bytes())
        self.assertIn("testnet", self.human("--testnet", "status").stdout)
        self.assertIn("mainnet", self.human("status").stdout)
        state = self.state()
        for container in state["containers"].values():
            container["State"]["Health"] = {"Status": "starting"}
        self.save(state)
        # Doctor's hints must select the same profile, not the Mainnet one.
        self.assertIn("zovereign --testnet status --watch", self.flat(self.human("--testnet", "doctor").stdout))

    def test_network_readiness_and_stopped_cutoff(self):
        s = self.state()
        s["runtime"] = {"phase": "ready", "node":{"blocks":3752904},
                        "consensus":{"state":"matched", "active":"NU7", "pq_transparent":True, "pq_compact":False}}
        self.save(s)
        self.assertIn("last supported block 3752904", self.human().stdout)
        self.assertIn("PQ address lookup: yes", self.human("health").stdout)
        self.assertIn("PQ compact data: no", self.human("doctor").stdout)
        s["runtime"]["consensus"].update(state="incompatible", reason="Different branch")
        self.save(s)
        self.assertIn("Different branch", self.human("health",ok=False).stdout)
        self.cli("stop")
        report = json.loads(self.cli("status").stdout)["readiness"]
        self.assertTrue(report["cached"])
        self.assertEqual(report["support"], "reached")
        self.assertIn("update --check", self.human("status").stdout)

    def old_runtime(self):
        state = self.state()
        legacy = ["ZAKURA_VERSION=1.9.0", "ZAKURA_DB_MAJOR=32", "ZTREAMER_VERSION=v0.2.0", "DATA_DIR=/data"]
        state["images"]["sha256:old"]["Config"]["Env"] = legacy
        c = state["containers"]["original"]
        c["Config"]["Env"] = legacy
        c["Mounts"].append({"Type":"volume","Destination":"/data/ztreamer-index","RW":True,"Name":"separate-index"})
        c["HostConfig"]["Mounts"] = [{"Target":"/data/ztreamer-index","VolumeOptions":{"Subpath":"ztreamer-index"}}]
        self.save(state)

    def migrate_copy(self, answer, success):
        result = subprocess.run([str(BINARY), "--config-dir", str(self.root / "config"), "--json", "--yes",
                                 "migrate", "--volume", "copy", "--image", "candidate"],
                                env=self.env, text=True, capture_output=True, input=answer+"\n")
        self.assertEqual(result.returncode == 0, success, result.stderr + result.stdout)

    def missing_source(self):
        self.old_runtime()
        state = self.state()
        template = "sha256:" + "a" * 64
        state["images"][template] = state["images"].pop("sha256:old")
        state["images"][template]["Id"] = template
        state["containers"]["original"]["State"].update(
            Running=False, Status="exited", ExitCode=1, StartedAt="2026-12-07T00:00:00Z")
        state["calls"] = []
        self.save(state)
        return template

    def test_stopped_source_halt_needs_exact_evidence(self):
        self.missing_source()
        state = self.state()
        state["log_stderr"] = "Zakura refuses to run past the last supported Mainnet height 3678627."
        self.save(state)
        self.assertEqual(json.loads(self.cli("status").stdout)["readiness"]["support"], "unknown")
        state["log_stderr"] = "Zakura refuses to run past the last supported Mainnet height 3660343."
        self.save(state)
        report = json.loads(self.cli("status").stdout)["readiness"]
        self.assertTrue(report["halt_logged"])
        self.assertEqual(report["support"], "exceeded")
        self.assertIsNone(report["height"])
        self.assertNotIn("repair --action restart", self.flat(self.human("doctor").stdout))
        self.assertNotIn("zovereign start", self.human("health", ok=False).stdout)
        self.assertIn("migrate --help", self.human("status").stdout)

    def test_missing_image_allows_only_read_only_checks_by_default(self):
        template = self.missing_source()
        check = ["update", "--local-image", "--image", "candidate"]
        result = json.loads(self.cli(*check, "--check").stdout)
        self.assertFalse(result["current_image_available"])
        self.assertEqual(result["current_contract"]["database_major"], "32")
        self.assertFalse(result["compatible"])
        self.assertIn("Original image missing", self.human(*check, "--check").stdout)
        self.cli(*check, "--yes", ok=False)
        plan = ["migrate", "--check", "--image", "candidate", "--volume", "copy"]
        blocked = json.loads(self.cli(*plan, ok=False).stdout)
        self.assertTrue(blocked["sufficient_space"])
        self.assertFalse(blocked["can_migrate"])
        self.migrate_copy("migrate", False)
        state = self.state()
        state["migration_space"] = False
        self.save(state)
        low = json.loads(self.cli(*plan, "--source-template", template, ok=False).stdout)
        self.assertFalse(low["can_migrate"])
        self.assertFalse(low["sufficient_space"])
        self.assertFalse(any(c[0] in ("stop", "rename", "create", "start", "update")
                             or (c[0] == "run" and c[-1] == "copy") for c in self.state()["calls"]))

    def test_recovery_template_checks_source_before_writing(self):
        template = self.missing_source()
        check = ["migrate", "--check", "--image", "candidate", "--volume", "copy", "--source-template"]
        self.cli(*check, "untrusted:latest", ok=False)
        initial = self.state()
        for field, new_value in (("Entrypoint", ["wrong"]), ("Env", ENV), ("User", "different"),
                                 ("Healthcheck", {"Test":["NONE"]})):
            state = copy.deepcopy(initial)
            state["images"][template]["Config"][field] = new_value
            self.save(state)
            self.cli(*check, template, ok=False)
        initial["containers"]["original"]["State"].update(Running=True, Status="running")
        self.save(initial)
        self.cli(*check, template, ok=False)
        self.assertFalse(any(c[0] == "stop" for c in self.state()["calls"]))

    def test_missing_source_recovery_and_rollback_keep_original_stopped(self):
        template = self.missing_source()
        path = self.root / "config/installation.json"
        args = ["migrate", "--image", "candidate", "--volume", "copy", "--source-template", template]
        report = json.loads(self.cli(*args, "--check").stdout)
        self.assertTrue(report["can_migrate"])
        self.assertFalse(report["source_image_available"])
        for answer, expected in [("no", False), ("migrate", True)]:
            result = subprocess.run([str(BINARY), "--config-dir", str(self.root / "config"), "--json", *args],
                                    env=self.env, text=True, capture_output=True, input=answer+"\n")
            self.assertEqual(result.returncode == 0, expected, result.stdout + result.stderr)
            if not expected:
                self.assertNotIn("replacement", self.state()["containers"])
        self.assertFalse(json.loads(path.read_text())["desired_running"])
        self.cli("start")
        self.cli("repair", "--action", "rollback", "--yes")
        restored = json.loads(path.read_text())
        self.assertFalse(restored["desired_running"])
        self.assertEqual(restored["volume"], "zovereign-data")
        self.assertEqual(restored["image"], "sha256:old")
        self.assertFalse(self.state()["containers"]["original"]["State"]["Running"])
        self.assertFalse(any(c[0] in ("start", "stop") and c[-1] == "original" for c in self.state()["calls"]))

    def test_migration_preflight_cancel_low_space(self):
        self.old_runtime()
        args = ("migrate", "--image", "candidate", "--volume", "copy", "--check")
        self.assertTrue(json.loads(self.cli(*args).stdout)["sufficient_space"])
        self.migrate_copy("yes", False)
        state = self.state()
        state["migration_space"] = False
        self.save(state)
        self.assertFalse(json.loads(self.cli(*args,ok=False).stdout)["sufficient_space"])
        self.migrate_copy("migrate", False)
        self.assertFalse(any(c[0]=="stop" for c in self.state()["calls"]))

    def test_migration_copies_nested_index_and_rolls_back_separate_volume(self):
        self.old_runtime()
        self.migrate_copy("migrate", True)
        cfg = self.root / "config/installation.json"
        self.assertEqual(json.loads(cfg.read_text())["volume"], "copy")
        calls = self.state()["calls"]
        copy_cmd = next(c for c in calls if c[0]=="run" and c[-1]=="copy")
        self.assertIn("type=volume,src=separate-index,dst=/data/ztreamer-index,readonly,volume-nocopy,volume-subpath=ztreamer-index",copy_cmd)
        create = next(c for c in calls if c[0]=="create")
        self.assertIn("type=volume,src=copy,dst=/data",create)
        self.assertNotIn("separate-index",str(create))
        self.cli("update", "--accept", "--yes", ok=False)
        self.cli("repair","--action","rollback","--yes")
        self.assertEqual(json.loads(cfg.read_text())["volume"], "zovereign-data")
        self.assertTrue(self.state()["containers"]["original"]["State"]["Running"])

    def test_interrupted_copy_can_restore_untouched_volume(self):
        self.old_runtime()
        s = self.state()
        s["copy_error"] = True
        self.save(s)
        self.migrate_copy("migrate", False)
        self.assertFalse(any(c[0]=="create" for c in self.state()["calls"]))
        self.cli("repair","--action","rollback","--yes")
        self.assertEqual(json.loads((self.root/"config/installation.json").read_text())["volume"], "zovereign-data")
        self.assertTrue(self.state()["containers"]["original"]["State"]["Running"])

    def test_setup_creates_a_managed_installation(self):
        self.fresh_setup()
        self.cli('setup','--image','candidate','--yes')
        create_default = next(c for c in self.state()['calls'] if c[0] == 'create')
        self.assertFalse(any(arg.startswith('DOWNLOAD_WORKERS=') for arg in create_default))
        self.assertTrue(self.state()['containers']['replacement']['State']['Running'])
        self.assertTrue((self.root/'config/installation.json').exists())

    def test_up_deduplicates_docker_info_preflight_calls(self):
        self.fresh_setup()
        self.cli('up', '--image', 'candidate', '--local-image', '--yes')
        state = self.state()
        calls = state['calls']
        self.assertEqual(
            [c for c in calls if c[0] == 'info'],
            [['info', '--format', '{{json .}}']],
            calls,
        )
        self.assertEqual(calls.count(['container', 'inspect', 'zovereign']), 2, calls)
        self.assertIn(['image', 'inspect', 'candidate'], calls)
        self.assertIn(['volume', 'create', 'zovereign-data'], calls)
        self.assertTrue(any(c[0] == 'create' for c in calls), calls)
        self.assertIn(['start', 'zovereign'], calls)
        self.assertTrue(state['containers']['replacement']['State']['Running'])
        config = json.loads((self.root / 'config/installation.json').read_text())
        self.assertEqual(config['engine_id'], 'vm-1')
        self.assertEqual(config['context'], 'fake-vm')
        self.assertEqual(config['container'], 'zovereign')
        self.assertEqual(config['volume'], 'zovereign-data')

        # DOCKER_HOST without a named context must still be rejected before creating resources.
        self.fresh_setup()
        env = {k: v for k, v in self.env.items() if k != 'DOCKER_CONTEXT'}
        env['DOCKER_HOST'] = 'tcp://127.0.0.1:2375'
        rejected = subprocess.run(
            [str(BINARY), '--config-dir', str(self.root / 'config'), '--json',
             'up', '--image', 'candidate', '--local-image', '--yes'],
            env=env, text=True, capture_output=True,
        )
        self.assertNotEqual(rejected.returncode, 0, rejected.stdout + rejected.stderr)
        self.assertIn('DOCKER_HOST', json.loads(rejected.stdout)['error'])
        rejected_calls = self.state()['calls']
        self.assertEqual(
            [c for c in rejected_calls if c[0] == 'info'],
            [['info', '--format', '{{json .}}']],
            rejected_calls,
        )
        self.assertFalse(
            any(c[0] in ('create', 'start') or c[:2] == ['volume', 'create'] for c in rejected_calls),
            rejected_calls,
        )
        self.assertFalse((self.root / 'config/installation.json').exists())

    def test_up_download_workers_bounds_and_update_preservation(self):
        for invalid in ('0', '17', 'abc'):
            self.fresh_setup()
            bad = self.cli('up', '--image', 'candidate', '--download-workers', invalid, '--yes', ok=False)
            self.assertEqual(bad.returncode, 2)
            self.assertEqual(self.state()['calls'], [])
        self.fresh_setup()
        self.cli('up', '--image', 'candidate', '--local-image', '--download-workers', '12', '--yes')
        create_custom = next(c for c in self.state()['calls'] if c[0] == 'create')
        self.assertIn('DOWNLOAD_WORKERS=12', create_custom)
        # Updating to another compatible image must preserve the configured worker count.
        state = self.state()
        newer = copy.deepcopy(IMAGE)
        newer['Id'] = 'sha256:newer'
        state['images']['newer'] = state['images']['sha256:newer'] = newer
        state['calls'] = []
        self.save(state)
        self.cli('update', '--local-image', '--image', 'newer', '--yes')
        recreate = next(c for c in self.state()['calls'] if c[0] == 'create')
        self.assertIn('DOWNLOAD_WORKERS=12', recreate)
    def test_failed_start_keeps_recoverable_installation(self):
        self.fresh_setup();s=self.state();s['fail_start']=True;self.save(s)
        self.cli('setup','--image','candidate','--yes',ok=False)
        self.assertTrue((self.root/'config/installation.json').exists())
        s=self.state();s['fail_start']=False;self.save(s)
        self.cli('start')
    def test_setup_rejects_unsupported_vm_and_low_volume_space(self):
        self.fresh_setup();s=self.state();s['arch']='riscv64';self.save(s)
        self.cli('setup','--image','candidate','--yes',ok=False)
        self.assertFalse(any(c[0]=='create' for c in self.state()['calls']))
        s=self.state();s['arch']='aarch64';s['free_bytes']=1024;self.save(s)
        self.cli('setup','--image','candidate','--yes',ok=False)
        self.assertFalse(any(c[0]=='create' for c in self.state()['calls']))
    def test_update_preserves_intentional_stop(self):
        self.cli('stop');self.cli('update','--image','candidate','--yes')
        self.assertFalse(self.state()['containers']['replacement']['State']['Running'])
    def test_closed_stdout_pipe_exits_without_a_panic(self):
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        try:
            result = subprocess.run([str(BINARY),'--config-dir',str(self.root/'config'),'--json','health'], env=self.env, stdout=write_fd, stderr=subprocess.PIPE, text=True)
        finally:
            os.close(write_fd)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertNotIn('panicked',result.stderr)
    def test_malformed_configuration_identifies_its_path(self):
        path=self.root/'config/installation.json'
        path.write_text('{broken')
        result=self.cli('status',ok=False)
        self.assertIn(str(path),json.loads(result.stdout)['error'])
    def test_adoption_and_json_controls(self):
        status=json.loads(self.cli('--health').stdout);self.assertTrue(status['ready'])
        self.assertEqual(json.loads(self.cli('connect').stdout)['bindings'][0]['HostPort'],'9067')
    def test_engine_change_refuses_mutation(self):
        s=self.state();s['engine']='other';self.save(s)
        self.cli('stop',ok=False)
        self.assertTrue(self.state()['containers']['original']['State']['Running'])
    def test_intentional_stop_is_not_undone_by_monitor(self):
        self.cli('stop')
        self.cli('agent','--once','--no-update-check')
        self.cli('repair','--yes',ok=False)
        self.assertFalse(self.state()['containers']['original']['State']['Running'])
        self.cli('start');self.assertTrue(self.state()['containers']['original']['State']['Running'])
    def test_incompatible_update_never_stops_runtime(self):
        s=self.state();s['images']['candidate']['Config']['Env']=[x.replace('DB_MAJOR=35','DB_MAJOR=31') for x in ENV];self.save(s)
        self.cli('update','--image','candidate','--yes',ok=False)
        self.assertFalse(any(c[0]=='stop' for c in self.state()['calls']))
    def previous_runtime(self, *names, zakura='1.10.0', ztreamer='v0.4.4'):
        previous = [x.replace('1.11.0', zakura).replace('v0.4.5', ztreamer) for x in ENV]
        s = self.state()
        for kind, name in names:
            s[kind][name]['Config']['Env'] = previous
        self.save(s)
    def test_same_format_runtime_updates_in_place_and_rolls_back(self):
        for idx, (zakura, ztreamer) in enumerate((('1.10.0', 'v0.4.4'), ('1.9.3', 'v0.4.3-nu8'))):
            if idx:
                self.tearDown()
                self.setUp()
            self.previous_runtime(('images', 'sha256:old'), ('containers', 'original'), zakura=zakura, ztreamer=ztreamer)
            self.assertIn(zakura, self.cli('status').stdout)
            check = json.loads(self.cli('update', '--check', '--local-image', '--image', 'candidate').stdout)
            self.assertTrue(check['compatible'], check)
            self.assertIn('Compatible runtime update available', self.human('update', '--check', '--local-image', '--image', 'candidate').stdout)
            self.cli('update', '--local-image', '--image', 'candidate', '--yes')
            s = self.state()
            self.assertTrue(s['containers']['replacement']['State']['Running'])
            self.assertFalse(any('volume' in c and 'rm' in c for c in s['calls']))
            self.cli('update', '--rollback', '--yes')
            s = self.state()
            self.assertTrue(s['containers']['original']['State']['Running'])
            self.assertFalse(s['containers']['replacement']['State']['Running'])
    def test_update_never_downgrades_to_the_previous_runtime(self):
        self.previous_runtime(('images', 'candidate'))
        check = json.loads(self.cli('update', '--check', '--local-image', '--image', 'candidate').stdout)
        self.assertFalse(check['compatible'], check)
        result = self.cli('update', '--local-image', '--image', 'candidate', '--yes', ok=False)
        self.assertIn('Update never downgrades', result.stdout + result.stderr)
        self.assertFalse(any(c[0] == 'stop' for c in self.state()['calls']))
    def test_doctor_checks_transparent_address_history(self):
        self.assertIn('Transparent history verified at 1 sampled blocks', self.human('doctor').stdout)
        s = self.state()
        s['address_history'] = {'ok': False, 'error': 'The address index is missing transaction aa at height 100'}
        self.save(s)
        doctor = self.human('doctor').stdout
        self.assertIn('cannot serve transparent address history', doctor)
        self.assertNotIn('missing transaction aa', doctor)
        self.assertIn('missing transaction aa', self.human('doctor', '--verbose').stdout)
        # The node is starting: wait for it, report no problem.
        s['address_history'] = {'ok': False, 'pending': True, 'error': 'Zakura RPC unavailable'}
        self.save(s)
        self.assertIn('Waiting for the node RPC', self.human('doctor').stdout)
        # An image without the check is too old to judge, not broken.
        s['address_history'] = 'old-image'
        self.save(s)
        doctor = self.human('doctor').stdout
        self.assertIn('runtime image is too old', doctor)
        self.assertNotIn('cannot serve transparent address history', doctor)
        self.assertFalse(any(c[0] in ('stop', 'create') for c in self.state()['calls']))
    def free_port(self):
        import socket
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            return str(probe.getsockname()[1])
    def wallet_server_settings(self, container):
        env = container['Config']['Env']
        mounts = {m['Destination']: m['Name'] for m in container['Mounts']}
        return ('ZOVEREIGN_WALLET_RPC=1' in env, container['HostConfig']['PortBindings'].get('8232/tcp'), mounts.get('/wallet-rpc'))
    def test_wallet_server_mode_is_opt_in_journaled_and_survives_updates(self):
        port = self.free_port()
        off = json.loads(self.cli('connect', '--device', 'server', '--remove').stdout)
        self.assertFalse(off['enabled'])
        shown = self.human('connect', '--device', 'server', '--remove').stdout
        self.assertIn('Wallet Server', shown)
        self.assertIn('Off', shown)
        self.assertFalse(any(c[0] in ('stop', 'create') for c in self.state()['calls']))
        report = json.loads(self.cli('connect', '--device', 'server', '--port', port, '--yes').stdout)
        self.assertTrue(report['enabled'], report)
        self.assertEqual(report['node_rpc'], f'http://127.0.0.1:{port}')
        self.assertEqual(report['cookie_volume'], 'zovereign-wallet-rpc')
        self.assertEqual(report['group'], 65532)
        self.assertIn(f'node_rpc = "http://127.0.0.1:{port}"', report['zipherd_toml'])
        self.assertIn('node_rpc_cookie = "/node/.cookie"', report['zipherd_toml'])
        # zipherd 0.3.0 panics at startup with compact_blocks set.
        self.assertFalse(any(line.startswith('compact_blocks') for line in report['zipherd_toml']))
        self.assertEqual(report['compact_blocks'], 'http://127.0.0.1:9067')
        s = self.state()
        self.assertIn(['volume', 'create', 'zovereign-wallet-rpc'], s['calls'])
        on = s['containers']['replacement']
        self.assertEqual(self.wallet_server_settings(on), (True, [{'HostIp': '127.0.0.1', 'HostPort': port}], 'zovereign-wallet-rpc'))
        self.assertIn('ZOVEREIGN_WALLET_RPC_GROUP=65532', on['Config']['Env'])
        self.assertEqual(on['HostConfig']['PortBindings']['9067/tcp'], [{'HostIp': '127.0.0.1', 'HostPort': '9067'}])
        self.assertEqual(on['Image'], 'sha256:old')
        # Journaled like an update: rollback restores the original container unchanged.
        self.assertIn('lose the node RPC while it restarts', self.human('update', '--rollback', ok=False).stderr)
        self.cli('update', '--rollback', '--yes')
        s = self.state()
        self.assertTrue(s['containers']['original']['State']['Running'])
        self.assertEqual(self.wallet_server_settings(s['containers']['original']), (False, None, None))
        # Enable again, keep it, then a runtime update preserves every setting.
        self.cli('connect', '--device', 'server', '--port', port, '--yes')
        self.cli('update', '--accept', '--yes')
        shown = self.human('connect', '--device', 'server').stdout
        self.assertIn('Node RPC', shown)
        self.assertIn('Address history', shown)
        self.assertIn('-v zovereign-wallet-rpc:/node:ro', shown)
        self.assertIn('On at http://127.0.0.1:', self.human('doctor').stdout)
        self.cli('update', '--local-image', '--image', 'candidate', '--yes')
        s = self.state()
        updated = next(c for c in s['containers'].values() if c['Name'] == '/zovereign')
        self.assertEqual(updated['Image'], 'sha256:new')
        self.assertEqual(self.wallet_server_settings(updated), (True, [{'HostIp': '127.0.0.1', 'HostPort': port}], 'zovereign-wallet-rpc'))
        self.cli('update', '--accept', '--yes')
        # Turning it off removes the settings but never the cookie volume.
        removed = json.loads(self.cli('connect', '--device', 'server', '--remove', '--yes').stdout)
        self.assertEqual(removed['cookie_volume_kept'], 'zovereign-wallet-rpc')
        s = self.state()
        current = next(c for c in s['containers'].values() if c['Name'] == '/zovereign')
        self.assertEqual(self.wallet_server_settings(current), (False, None, None))
        self.assertFalse(any(c[:2] == ['volume', 'rm'] for c in s['calls']))
    def test_wallet_server_mode_refuses_a_node_without_address_history(self):
        s = self.state()
        s['address_history'] = {'ok': False, 'error': 'The address index is missing transaction aa at height 100'}
        self.save(s)
        result = self.cli('connect', '--device', 'server', '--port', self.free_port(), '--yes', ok=False)
        self.assertIn('cannot serve transparent address history', result.stdout + result.stderr)
        self.assertFalse(any(c[0] in ('stop', 'create') for c in self.state()['calls']))
        s['address_history'] = {'ok': False, 'pending': True, 'error': 'Zakura RPC unavailable'}
        self.save(s)
        result = self.cli('connect', '--device', 'server', '--port', self.free_port(), '--yes', ok=False)
        self.assertIn('not answering yet', result.stdout + result.stderr)
        # An image from before wallet server mode would ignore its settings.
        s['address_history'] = 'old-image'
        self.save(s)
        result = self.cli('connect', '--device', 'server', '--port', self.free_port(), '--yes', ok=False)
        self.assertIn('predates wallet server mode', result.stdout + result.stderr)
        self.assertFalse(any(c[0] in ('stop', 'create') for c in self.state()['calls']))

    def test_wallet_server_mode_waits_for_a_ready_node(self):
        s = self.state()
        s['health_error'] = 'Zakura is catching up to the network'
        self.save(s)
        result = self.cli('connect', '--device', 'server', '--port', self.free_port(), '--yes', ok=False)
        self.assertIn("reports Ready", result.stdout + result.stderr)
        self.assertFalse(any(c[0] in ('stop', 'create') for c in self.state()['calls']))

    def test_wallet_server_mode_refuses_a_volume_subpath_it_cannot_recreate(self):
        s = self.state()
        s['containers']['original']['HostConfig']['Mounts'] = [
            {'Type': 'volume', 'Source': 'zovereign-data', 'Target': '/data/ztreamer-index',
             'VolumeOptions': {'Subpath': 'ztreamer-index'}}]
        self.save(s)
        result = self.cli('connect', '--device', 'server', '--port', self.free_port(), '--yes', ok=False)
        self.assertIn('volume subpath', result.stdout + result.stderr)
        self.assertFalse(any(c[0] in ('stop', 'create') for c in self.state()['calls']))
    def test_wallet_server_mode_refuses_an_occupied_port_before_stopping(self):
        import socket
        with socket.socket() as busy:
            busy.bind(('127.0.0.1', 0))
            busy.listen()
            result = self.cli('connect', '--device', 'server', '--port', str(busy.getsockname()[1]), '--yes', ok=False)
        self.assertIn('already in use', result.stdout + result.stderr)
        self.assertFalse(any(c[0] in ('stop', 'create') for c in self.state()['calls']))
    def test_local_image_check_and_update_do_not_pull(self):
        self.cli('update','--check','--local-image','--image','candidate')
        self.cli('update','--local-image','--image','candidate','--yes')
        self.assertFalse(any(c[0]=='pull' for c in self.state()['calls']))
        self.assertTrue(self.state()['containers']['replacement']['State']['Running'])
    def test_update_retains_original_and_rollback_stops_replacement(self):
        self.cli('update','--image','candidate','--yes')
        s=self.state();self.assertFalse(s['containers']['original']['State']['Running']);self.assertTrue(s['containers']['replacement']['State']['Running'])
        self.cli('update','--rollback','--yes')
        s=self.state();self.assertTrue(s['containers']['original']['State']['Running']);self.assertFalse(s['containers']['replacement']['State']['Running'])
        self.assertEqual(s['containers']['original']['Name'],'/zovereign')
    def test_creation_failure_is_recoverable_from_journal(self):
        s=self.state();s['fail_create']=True;self.save(s)
        self.cli('update','--image','candidate','--yes',ok=False)
        config=json.loads((self.root/'config/installation.json').read_text());self.assertEqual(config['pending']['stage'],'old_retained')
        self.cli('repair','--action','rollback','--yes')
        self.assertTrue(self.state()['containers']['original']['State']['Running'])
    def test_accept_removes_only_retained_container(self):
        self.cli('update','--image','candidate','--yes');self.cli('update','--accept','--yes')
        self.assertEqual(list(self.state()['containers']),['replacement'])
        self.assertFalse(any('volume' in c and 'rm' in c for c in self.state()['calls']))
    def test_startup_template_handles_spaces(self):
        r=self.cli('startup','render','--platform','linux');self.assertIn('agent',json.loads(r.stdout)['template'])
    def test_monitor_finds_docker_from_installer_environment_on_both_platforms(self):
        tools = self.root / 'tools & bins $25%'
        tools.mkdir()
        (tools / 'docker').symlink_to(ROOT / 'tests/fake_docker.py')
        self.env.pop('ZOVEREIGN_DOCKER')
        self.env['PATH'] = str(tools) + os.pathsep + self.env['PATH']
        self.env['DOCKER_CONFIG'] = str(self.root / 'docker config & $25%')
        for platform in ('linux', 'macos'):
            with self.subTest(platform=platform):
                rendered = json.loads(self.cli('startup', 'render', '--platform', platform).stdout)
                recorded = monitor_environment(rendered['template'], platform)
                self.assertEqual(recorded.get('DOCKER_CONFIG'), self.env['DOCKER_CONFIG'])
                environment = {'HOME': os.environ['HOME'], 'PATH': '',
                               'FAKE_DOCKER_STATE': str(self.path), **recorded}
                result = subprocess.run([str(BINARY), '--config-dir', str(self.root / 'config'),
                                         'agent', '--once', '--no-update-check'],
                                        env=environment, text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                report = json.loads((self.root / 'config/monitor.json').read_text())
                self.assertNotIn('error', report['status'], report)
                self.assertEqual(report['status']['state'], 'running')

    def test_monitor_preserves_explicit_docker_executable(self):
        for platform in ('linux', 'macos'):
            with self.subTest(platform=platform):
                rendered = json.loads(self.cli('startup', 'render', '--platform', platform).stdout)
                recorded = monitor_environment(rendered['template'], platform)
                self.assertEqual(recorded.get('ZOVEREIGN_DOCKER'), self.env['ZOVEREIGN_DOCKER'])

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'systemd installation adapter runs on Linux')
    def test_linux_user_service_respects_xdg_config_home(self):
        tools = self.root / 'service-tools'
        tools.mkdir()
        systemctl = tools / 'systemctl'
        systemctl.write_text('#!/bin/sh\nexit 0\n')
        systemctl.chmod(0o755)
        self.env['PATH'] = str(tools) + os.pathsep + self.env['PATH']
        self.env['XDG_CONFIG_HOME'] = str(self.root / 'custom-config')
        result = json.loads(self.cli('startup', 'install', '--yes').stdout)
        expected = self.root / 'custom-config/systemd/user/zovereign-monitor.service'
        self.assertEqual(result['service_file'], str(expected))
        self.assertTrue(expected.is_file())
        self.cli('startup', 'uninstall', '--yes')
        self.assertFalse(expected.exists())

    def test_monitor_uninstall_does_not_recapture_installation_environment(self):
        if os.uname().sysname != 'Linux':
            self.skipTest('systemd installation adapter runs on Linux')
        tools = self.root / 'service-tools'
        tools.mkdir()
        systemctl = tools / 'systemctl'
        systemctl.write_text('#!/bin/sh\nexit 0\n')
        systemctl.chmod(0o755)
        self.env['PATH'] = str(tools) + os.pathsep + self.env['PATH']
        self.env['XDG_CONFIG_HOME'] = str(self.root / 'custom-config')
        self.cli('startup', 'install', '--yes')
        # A custom executable override is no longer usable; removal still works.
        self.env['ZOVEREIGN_DOCKER'] = ''
        self.cli('startup', 'uninstall', '--yes')
    @unittest.skipUnless(os.uname().sysname == 'Linux', 'systemd installation adapter runs on Linux')
    def test_non_systemd_host_fails_before_writing_a_service(self):
        tools = self.root / 'service-tools'
        tools.mkdir()
        systemctl = tools / 'systemctl'
        systemctl.write_text('#!/bin/sh\nexit 1\n')
        systemctl.chmod(0o755)
        self.env['PATH'] = str(tools) + os.pathsep + self.env['PATH']
        self.env['XDG_CONFIG_HOME'] = str(self.root / 'custom-config')
        result = self.cli('startup', 'install', '--yes', ok=False)
        self.assertIn('existing supervisor', json.loads(result.stdout)['error'])
        self.assertFalse((self.root / 'custom-config/systemd').exists())
    def test_setup_supports_native_linux_architecture_names(self):
        for architecture in ('x86_64', 'amd64', 'aarch64', 'arm64'):
            with self.subTest(architecture=architecture):
                self.fresh_setup()
                state = self.state()
                state['arch'] = architecture
                self.save(state)
                self.cli('setup', '--image', 'candidate', '--yes')
                self.assertTrue(self.state()['containers']['replacement']['State']['Running'])
    def test_monitor_identifies_missing_docker_executable_and_cause(self):
        missing = self.root / 'missing-docker'
        self.env['ZOVEREIGN_DOCKER'] = str(missing)
        self.cli('agent', '--once', '--no-update-check')
        report = json.loads((self.root / 'config/monitor.json').read_text())
        self.assertIn(str(missing), report['status']['error'])
        self.assertIn('os error 2', report['status']['error'])

    def test_bare_command_is_an_overview_with_one_next_step(self):
        gib = 1024**3
        state = self.state()
        state['runtime'] = {'phase': 'ready', 'compact_block_height': 499,
                            'node': {'blocks': 500, 'estimatedheight': 501},
                            'storage': {'used_bytes': 400 * gib, 'free_bytes': 488 * gib, 'total_bytes': 900 * gib}}
        self.save(state)
        home = self.human().stdout
        for expected in ['✓ Ready', '500 of about 501 blocks',
                         '400 GiB used, 488 GiB free of 900 GiB',
                         'Wallet endpoint  127.0.0.1:9067', 'Update           Not checked yet',
                         'Next: Run `zovereign connect`']:
            self.assertIn(expected, home)
        self.assertEqual(home.count('Next:'), 1)
        # The monitor's cached release check feeds the overview without a network call.
        (self.root / 'config/release.json').write_text(json.dumps(
            {'checked_at': 0, 'tag': 'v9.9.9', 'available': True, 'comparison_known': True}))
        home = self.human().stdout
        self.assertIn('Release v9.9.9 available', home)
        self.assertIn('Next: Release v9.9.9 is available. Review it with `zovereign update --check`.', home)
        report = json.loads(self.cli().stdout)
        self.assertEqual(report['runtime'], state['runtime'])
        self.assertEqual(report['overview']['wallet_endpoints'], ['127.0.0.1:9067'])
        self.assertEqual(report['overview']['release']['tag'], 'v9.9.9')
        self.assertIn('update --check', report['overview']['next'])
        state['containers']['original']['State']['Health']['Status'] = 'unhealthy'
        self.save(state)
        home = self.human().stdout
        self.assertIn('Needs attention', home)
        self.assertIn('Wallet health check failed', home)
        self.assertIn('Next: Run `zovereign health`', home)
        self.assertNotIn('status --watch', home)
        self.assertIn('zovereign health', json.loads(self.cli().stdout)['overview']['next'])
        self.cli('stop')
        home = self.human().stdout
        self.assertIn('• Stopped', home)
        self.assertIn('Next: Run `zovereign start`', home)

    def test_daily_human_reports(self):
        self.assertIn('your node can serve a wallet', self.human('health').stdout)
        self.assertIn('no problems found', self.human('doctor').stdout)
        self.assertIn('2MB / 3MB', self.human('stats').stdout)
        output = self.human('connect').stdout
        self.assertIn('Wallet endpoint  http://127.0.0.1:9067', output)
        self.assertIn('Unverified', output)
        self.assertIn('zovereign connect --test http://127.0.0.1:9067', output)
        check = ['update', '--local-image', '--image', 'candidate']
        self.assertIn('Compatible runtime update available', self.human(*check, '--check').stdout)
        self.assertIn('previous container retained', self.human(*check, '--yes').stdout)
        self.assertIn('Previous runtime restored', self.human('update', '--rollback', '--yes').stdout)

    def test_noninteractive_connect_uses_only_unambiguous_plaintext_loopback(self):
        state = self.state()
        container = state['containers']['original']
        for hosts, tls, endpoint in [
            (['::1'], False, 'http://[::1]:19067'),
            (['0.0.0.0'], False, None),
            (['127.0.0.1', '::1'], False, None),
            (['127.0.0.1'], True, None),
        ]:
            with self.subTest(hosts=hosts, tls=tls):
                bindings = [{'HostIp': host, 'HostPort': '19067'} for host in hosts]
                container['HostConfig']['PortBindings']['9067/tcp'] = bindings
                container['Config']['Env'] = ENV + (['TLS_CERT=/fixture/cert'] if tls else [])
                self.save(state)
                output = self.human('connect').stdout
                if endpoint:
                    self.assertIn('Wallet endpoint  ' + endpoint, output)
                else:
                    self.assertNotIn('http://', output)
                    for host in hosts:
                        self.assertIn('19067 on ' + host, output)
                self.assertEqual(json.loads(self.cli('connect').stdout)['bindings'], bindings)

    def test_unmeasured_ztreamer_catchup_offers_watch_and_diagnosis(self):
        state = self.state()
        error = '[zovereign] ERROR: grpcurl exited with status 1'
        runtime = {'phase': 'syncing', 'service': 'ztreamer', 'node': {'blocks': 500}}
        state.update(runtime=runtime, health_error=error)
        self.save(state)
        report = self.human('health', ok=False).stdout
        self.assertIn('may still be catching up', report)
        self.assertIn('zovereign status --watch', report)
        self.assertIn('zovereign doctor', report)
        self.assertIn(error, self.human('--verbose', 'health', ok=False).stdout)
        self.assertFalse(json.loads(self.cli('health', ok=False).stdout)['ready'])
        runtime['wallet_server_height'] = 500
        self.save(state)
        self.assertNotIn('zovereign status --watch', self.human('health', ok=False).stdout)

    def test_checklists_show_observations_and_copyable_recovery(self):
        self.assertIn('✓  Wallet endpoint', self.human('health').stdout)
        self.assertIn('✓  Data volume', self.human('doctor').stdout)
        self.assertIn('✓  Compatibility', self.human('update','--check','--local-image','--image','candidate').stdout)
        state = self.state()
        state.update(volume_free_bytes=2*1024**3, log_stderr='ztreamerd: MDB_PAGE_NOTFOUND')
        state['containers']['original']['HostConfig']['Memory'] = 1024**3
        state['containers']['original']['State'].update(OOMKilled=True, Error='port is already allocated', Health={'Status':'unhealthy'})
        self.save(state)
        report = self.human('doctor').stdout
        collapsed = self.flat(report)
        for evidence in ['✗ Memory', '.HostConfig.Memory', 'zovereign check', '✗ Data volume',
                         'docker --context fake-vm exec zovereign df -h /data', '2.00 GiB free',
                         '✗ Wallet index', 'zovereign repair --action rebuild-index', '✗ Wallet health',
                         'zovereign health --verbose', 'docker --context fake-vm ps --format',
                         'docker --context fake-vm update --memory', 'ZOVEREIGN_CONFIG_DIR=']:
            self.assertIn(evidence, collapsed)
        self.assertNotIn('repair --action restart', collapsed)
        state.update(log_stderr='Zakura RocksDB CORRUPTION', volume_free_bytes=800*1024**3)
        state['containers']['original']['State'].update(OOMKilled=False, Error='')
        self.save(state)
        self.assertNotIn('repair --action rebuild-index', self.flat(self.human('doctor').stdout))
        state.update(log_stderr='')
        self.save(state)
        self.assertIn('zovereign repair --action restart', self.flat(self.human('doctor').stdout))
        self.cli('stop')
        stopped = self.human('doctor').stdout
        self.assertIn('No live check while stopped', stopped)
        self.assertNotIn('✓  Data volume', stopped)
        self.assertNotIn('repair --action restart', self.flat(stopped))

    def test_health_distinguishes_sync_and_probe_failure(self):
        state = self.state()
        state.update(runtime={'phase':'syncing', 'service':'zakura'}, health_error='Zakura is catching up to the network')
        self.save(state)
        self.assertIn('zovereign status --watch', self.human('health', ok=False).stdout)
        # In wallet server mode the node writes its RPC cookie only once it is up.
        state.update(runtime={'phase':'unknown'}, health_error='Zakura RPC is starting: its cookie is not written yet')
        self.save(state)
        starting = self.human('health', ok=False).stdout
        self.assertIn('Waiting for sync', starting)
        self.assertNotIn('Not ready', starting)
        state.update(runtime={'phase':'syncing', 'service':'ztreamer'}, health_error='ztreamer is not serving mainnet')
        self.save(state)
        self.assertIn('zovereign doctor', self.human('health', ok=False).stdout)
        self.assertIn(state['health_error'], self.human('--verbose','health', ok=False).stdout)

    def test_doctor_reports_errors_from_both_log_streams_without_mutating(self):
        state = self.state()
        state['log_stderr'] = 'CORRUPTION: compact-block cache needs recovery'
        state['containers']['original']['State'].update(OOMKilled=True, Health={'Status': 'unhealthy'})
        self.save(state)
        report = json.loads(self.cli('doctor').stdout)
        findings = ' '.join(report['findings'])
        self.assertIn('Out of memory', findings)
        self.assertIn('Health checks failed', findings)
        self.assertIn('corruption', findings)
        self.assertFalse(any(call[0] in ('stop', 'start', 'restart', 'rm') for call in self.state()['calls']))

    def test_restart_repair_and_policy_controls_preserve_volume(self):
        self.cli('startup', 'disable', '--yes')
        self.assertEqual(self.state()['containers']['original']['HostConfig']['RestartPolicy']['Name'], 'no')
        self.cli('startup', 'enable', '--yes')
        self.cli('repair', '--action', 'restart', '--yes')
        container = self.state()['containers']['original']
        self.assertTrue(container['State']['Running'])
        self.assertEqual(container['Mounts'][0]['Name'], 'zovereign-data')
        self.assertFalse(any(call[:2] == ['volume', 'rm'] for call in self.state()['calls']))

    def test_foundation_configuration_remains_usable_after_upgrade(self):
        path = self.root / 'config/installation.json'
        record = json.loads(path.read_text())
        record.pop('pending', None)
        record.pop('previous', None)
        path.write_text(json.dumps(record))
        self.assertEqual(json.loads(self.cli('status').stdout)['state'], 'running')
        self.cli('stop')
        self.cli('start')
        self.assertTrue(self.state()['containers']['original']['State']['Running'])

    def test_rollback_refuses_a_replacement_with_an_unrelated_volume(self):
        self.cli('update', '--image', 'candidate', '--yes')
        state = self.state()
        state['containers']['replacement']['Mounts'][0]['Name'] = 'unrelated-data'
        self.save(state)
        before = len(state['calls'])
        self.cli('update', '--rollback', '--yes', ok=False)
        state = self.state()
        self.assertTrue(state['containers']['replacement']['State']['Running'])
        self.assertFalse(state['containers']['original']['State']['Running'])
        self.assertFalse(any(call[0] in ('stop', 'start', 'rename', 'update', 'rm') for call in state['calls'][before:]))

    def test_release_checks_respect_offline_mode_and_cache_known_comparisons(self):
        tools = self.root / 'release-tools'
        tools.mkdir()
        response = self.root / 'release-response.json'
        calls = self.root / 'release-calls.txt'
        curl = tools / 'curl'
        curl.write_text('#!/usr/bin/env python3\nimport os\nfrom pathlib import Path\nwith Path(os.environ["FAKE_RELEASE_CALLS"]).open("a") as log: log.write("call\\n")\nprint(Path(os.environ["FAKE_RELEASE_RESPONSE"]).read_text())\n')
        curl.chmod(0o755)
        self.env.update(PATH=str(tools) + os.pathsep + self.env['PATH'],
                        FAKE_RELEASE_RESPONSE=str(response), FAKE_RELEASE_CALLS=str(calls))
        state = self.state()
        state['images']['sha256:old']['Config']['Labels'] = {'org.opencontainers.image.revision': 'a' * 40}
        self.save(state)
        self.cli('agent', '--once', '--no-update-check')
        self.assertFalse(calls.exists())
        cache = self.root / 'config/release.json'
        for target, known in (('b' * 40, True), ('main', False)):
            with self.subTest(target=target):
                cache.unlink(missing_ok=True)
                response.write_text(json.dumps({'tag_name': 'v0.2.0', 'target_commitish': target,
                                               'html_url': 'https://github.com/zcashlabs/zovereign/releases/tag/v0.2.0'}))
                before = calls.read_text().count('call') if calls.exists() else 0
                self.cli('agent', '--once')
                report = json.loads(cache.read_text())
                self.assertEqual(report['comparison_known'], known)
                self.assertEqual(report['available'], known)
                self.cli('agent', '--once')
                self.assertEqual(calls.read_text().count('call'), before + 1)
        self.assertTrue(self.state()['containers']['original']['State']['Running'])

    def test_setup_rejects_unsupported_versions_before_creating_storage(self):
        for key, value in (('ZAKURA_VERSION', '2.0.0'), ('ZAKURA_DB_MAJOR', '31'),
                           ('ZTREAMER_VERSION', 'v99.0.0')):
            with self.subTest(key=key):
                self.fresh_setup()
                state = self.state()
                state['images']['candidate']['Config']['Env'] = [
                    f'{key}={value}' if item.startswith(key + '=') else item for item in ENV]
                self.save(state)
                self.cli('setup', '--image', 'candidate', '--yes', ok=False)
                self.assertFalse((self.root / 'config/installation.json').exists())
                self.assertFalse(any(call[0] == 'create' or call[:2] == ['volume', 'create']
                                     for call in self.state()['calls']))

    def test_adoption_rejects_unsupported_versions_without_changing_runtime(self):
        import shutil
        for key, value in (('ZAKURA_VERSION', '2.0.0'), ('ZAKURA_DB_MAJOR', '31'),
                           ('ZTREAMER_VERSION', 'v99.0.0')):
            with self.subTest(key=key):
                shutil.rmtree(self.root / 'config')
                state = self.state()
                state['containers']['original']['Config']['Env'] = [
                    f'{key}={value}' if item.startswith(key + '=') else item for item in ENV]
                self.save(state)
                self.cli('adopt', '--yes', ok=False)
                self.assertFalse((self.root / 'config/installation.json').exists())
                self.assertTrue(self.state()['containers']['original']['State']['Running'])
                self.assertFalse(any(call[0] in ('start', 'stop', 'rm', 'create')
                                     for call in self.state()['calls']))

    def test_setup_refreshes_a_cached_tag_and_pins_the_pulled_image(self):
        self.fresh_setup()
        state = self.state()
        state['images']['candidate'] = copy.deepcopy(IMAGE)
        fresh = copy.deepcopy(IMAGE)
        fresh['Id'] = 'sha256:fresh'
        state['registry_images'] = {'candidate': fresh}
        self.save(state)
        self.cli('setup', '--image', 'candidate', '--yes')
        state = self.state()
        self.assertIn(['pull', 'candidate'], state['calls'])
        self.assertEqual(state['containers']['replacement']['Image'], 'sha256:fresh')
        self.assertEqual(json.loads((self.root / 'config/installation.json').read_text())['image'],
                         'sha256:fresh')
        self.assertEqual(next(call for call in state['calls'] if call[0] == 'create')[-1],
                         'sha256:fresh')

    def test_setup_does_not_fall_back_to_cache_after_a_failed_pull(self):
        self.fresh_setup()
        state = self.state()
        state['fail_pull'] = True
        self.save(state)
        self.cli('setup', '--image', 'candidate', '--yes', ok=False)
        state = self.state()
        self.assertIn(['pull', 'candidate'], state['calls'])
        self.assertFalse(any(call[0] == 'create' or call[:2] == ['volume', 'create']
                             for call in state['calls']))
        self.assertFalse((self.root / 'config/installation.json').exists())

    def test_setup_local_image_never_pulls_and_requires_a_cached_image(self):
        self.fresh_setup()
        state = self.state()
        state['fail_pull'] = True
        self.save(state)
        self.cli('setup', '--local-image', '--image', 'candidate', '--yes')
        self.assertFalse(any(call[0] == 'pull' for call in self.state()['calls']))
        self.fresh_setup()
        state = self.state()
        del state['images']['candidate']
        self.save(state)
        self.cli('setup', '--local-image', '--image', 'candidate', '--yes', ok=False)
        self.assertFalse(any(call[0] in ('pull', 'create') or call[:2] == ['volume', 'create']
                             for call in self.state()['calls']))

    def test_configured_setup_and_adoption_fail_before_confirmation(self):
        record = (self.root / 'config/installation.json').read_bytes()
        before = self.state()['calls']
        for command in ('adopt', 'setup'):
            with self.subTest(command=command):
                result = self.cli(command, ok=False)
                self.assertIn('already configured', json.loads(result.stdout)['error'])
                self.assertNotIn('Run interactively', result.stdout)
                self.assertNotIn('[y/N]', result.stderr)
                self.assertEqual(self.state()['calls'], before)
                self.assertEqual((self.root / 'config/installation.json').read_bytes(), record)

    def test_docker_uses_a_stable_locale_for_captured_and_streamed_commands(self):
        self.env.update(LANG='fr_FR.UTF-8', LC_ALL='fr_FR.UTF-8')
        state = self.state()
        state['locales'] = []
        self.save(state)
        self.cli('status')
        self.cli('logs')
        locales = self.state()['locales']
        self.assertTrue(locales)
        self.assertTrue(all(value == {'LANG': 'C', 'LC_ALL': 'C'} for value in locales), locales)

    def test_missing_ztreamer_version_identifies_selected_profile_container(self):
        state = self.state()
        state['containers']['original']['Config']['Env'] = [
            entry for entry in ENV if not entry.startswith('ZTREAMER_VERSION=')
        ]
        self.save(state)
        output = self.human('status', ok=False).stderr
        self.assertIn('ZTREAMER_VERSION', output)
        self.assertIn('profile selects container zovereign', output)
        self.assertIn('docker --context fake-vm ps -a', output)
        self.assertEqual(json.loads(self.cli('status', ok=False).stdout)['error'],
                         'Image is missing ZTREAMER_VERSION')
        self.assertIn('Image is missing ZTREAMER_VERSION', self.human('--verbose', 'status', ok=False).stderr)

    def test_local_and_remote_docker_diagnostics(self):
        state = self.state()
        state['info_error'] = 'Cannot connect to the Docker daemon: connection refused'
        for endpoint, expected in [('unix:///tmp/test.sock', 'local Docker engine'),
                                   ('ssh://user@node.example', 'selected Docker host')]:
            with self.subTest(endpoint=endpoint):
                state['socket'] = endpoint
                self.save(state)
                result = self.human('check', ok=False)
                self.assertIn(expected, result.stderr)
                self.assertNotIn('connection refused', result.stderr)
                self.assertIn('connection refused', self.human('--verbose','check',ok=False).stderr)
                self.assertIn('connection refused', json.loads(self.cli('check',ok=False).stdout)['error'])

    def test_unwrapped_os_error_offers_diagnosis_only_in_human_output(self):
        lock = self.root / 'config/operation.lock'
        lock.unlink()
        lock.mkdir()  # Opening a directory for writing fails even when the suite runs as root.
        normal = self.human('--context', 'fake-vm', 'start', ok=False)
        verbose = self.human('--verbose', 'start', ok=False)
        machine = self.cli('start', ok=False)
        raw = json.loads(machine.stdout)['error']
        self.assertIn('os error', raw)
        self.assertEqual([normal.returncode, verbose.returncode, machine.returncode], [1, 1, 1])
        self.assertEqual(verbose.stderr.strip(), 'Error: ' + raw)
        self.assertIn(raw, normal.stderr)
        self.assertIn('Run `zovereign doctor', normal.stderr)
        self.assertIn('--config-dir', normal.stderr)
        self.assertIn(str(self.root / 'config'), normal.stderr)
        self.assertIn('--context fake-vm', normal.stderr)
        self.assertNotIn('--verbose', normal.stderr)

    def test_complete_errors_do_not_offer_empty_verbose_detail(self):
        self.fresh_setup()
        for args, ok in [(('status',), False),
                         (('update', '--check', '--local-image', '--image', 'candidate'), False),
                         (('update', '--check'), True)]:
            with self.subTest(command=' '.join(args)):
                result = self.human(*args, ok=ok)
                output = result.stdout + result.stderr
                self.assertIn("'zovereign up' to set up a node", output)
                self.assertIn("'zovereign adopt --container NAME'", output)
                self.assertNotIn('--verbose', output)
                self.assertNotIn('Update check', output)
                self.assertNotIn('zovereign doctor', output)

    def test_disk_and_port_diagnostics(self):
        self.fresh_setup()
        state = self.state()
        state['free_bytes'] = 50 * 1024**3
        self.save(state)
        args = ['setup','--local-image','--image','candidate','--yes']
        self.assertIn('Volume zovereign-data has 50 GiB free', self.human(*args, ok=False).stderr)
        state['free_bytes'] = 800 * 1024**3
        state['start_error'] = 'failed to bind host port for 0.0.0.0:19067:172.17.0.2:9067/tcp: address already in use'
        self.save(state)
        self.assertIn('Host port 19067 is already in use', self.human(*args, ok=False).stderr)

    def test_unrelated_inspect_failures_never_trigger_setup(self):
        for message in ('Error response from daemon: Docker context test not found',
                        'Cannot connect to the daemon: No such file or directory',
                        'SSH transport failed: No such image: candidate'):
            with self.subTest(message=message):
                self.fresh_setup()
                state = self.state()
                state['inspect_errors'] = {'container': message}
                self.save(state)
                result = self.cli('setup', '--image', 'candidate', '--yes', ok=False)
                self.assertIn(message, json.loads(result.stdout)['error'])
                self.assertFalse(any(call[0] in ('pull', 'create', 'start') or
                                     call[:2] == ['volume', 'create'] for call in self.state()['calls']))
                self.assertFalse((self.root / 'config/installation.json').exists())

    def test_first_run_and_explicit_setup_use_identical_defaults(self):
        observations = []
        for command in ((), ('setup',), ('up',)):
            self.fresh_setup()
            state = self.state()
            state['images']['ghcr.io/zcashlabs/zovereign:latest'] = copy.deepcopy(IMAGE)
            self.save(state)
            self.cli(*command, '--yes')
            observations.append((self.state()['calls'],
                                 json.loads((self.root / 'config/installation.json').read_text())))
        self.assertEqual(observations[0], observations[1])
        self.assertEqual(observations[0], observations[2])

    def test_update_search_is_check_and_source_builds_skip_cli_updates(self):
        search = json.loads(self.cli('update', '--search', '--image', 'candidate').stdout)
        check = json.loads(self.cli('update', '--check', '--image', 'candidate').stdout)
        self.assertEqual(search, check)
        self.assertNotIn('cli_update', search)
        if 'ZOVEREIGN_TEST_BINARY' not in os.environ:  # the default debug build is a source build
            result = json.loads(self.cli('update', '--cli-only', '--yes').stdout)
            self.assertEqual(result['cli_update'], 'unavailable for source builds; rerun the installer')

    def test_testnet_check_shows_a_real_storage_minimum_without_a_false_warning(self):
        state = self.state()
        state.update(arch='x86_64', cpus=12, memory=33547161600)
        self.save(state)

        report = json.loads(self.cli('--testnet', 'check').stdout)
        self.assertEqual(report['network'], 'testnet')
        self.assertEqual(report['minimum_disk_gib'], 60)
        self.assertEqual(report['warnings'], [])
        self.assertIn('at least 60 GiB free', report['storage'])

        human = self.human('--testnet', 'check').stdout
        self.assertIn('Public Testnet', human)
        self.assertIn('•  Storage       Checked on the data volume during setup (min 60 GiB free)', human)
        self.assertNotIn('Warning', human)
        self.assertNotIn('1 TB SSD', human)

    def test_check_human_and_json_output(self):
        state = self.state()
        state.update(arch='x86_64', cpus=12, memory=33547161600)
        self.save(state)

        json_report = json.loads(self.cli('check').stdout)
        self.assertTrue(json_report['ready'])
        self.assertEqual(json_report['memory_bytes'], 33547161600)
        self.assertEqual(json_report['cpus'], 12)
        self.assertEqual(json_report['engine_id'], 'vm-1')

        human = subprocess.run(
            [str(BINARY), '--config-dir', str(self.root / 'config'), 'check'],
            env=self.env, text=True, capture_output=True,
        )
        self.assertEqual(human.returncode, 0, human.stdout + human.stderr)
        self.assertIn('Preflight Check', human.stdout)
        self.assertIn('✓ Ready', human.stdout)
        self.assertIn('✓  Docker        linux (x86_64)', human.stdout)
        self.assertIn('✓  CPUs          12 available', human.stdout)
        self.assertIn('(min 4)', human.stdout)
        self.assertIn('✓  Memory        31.24 GiB available', human.stdout)
        self.assertIn('(min 15 GiB)', human.stdout)
        self.assertIn('•  Storage', human.stdout)
        self.assertIn('•  CPU flags', human.stdout)
        self.assertIn("Next: run 'zovereign up'", human.stdout)
        self.assertNotIn('engine id', human.stdout)
        self.assertNotIn('issues: []', human.stdout)

        self.fresh_setup()
        state = self.state()
        state.update(arch='x86_64', cpus=2, memory=8 * 1024**3, driver='vfs')
        self.save(state)

        failing = subprocess.run(
            [str(BINARY), '--config-dir', str(self.root / 'config'), 'check'],
            env=self.env, text=True, capture_output=True,
        )
        self.assertEqual(failing.returncode, 1, failing.stdout + failing.stderr)
        self.assertIn('✗ Not ready', failing.stdout)
        self.assertIn('✗  CPUs          2 available (min 4)', failing.stdout)
        self.assertIn('✗  Memory        8.00 GiB available (min 15 GiB)', failing.stdout)
        self.assertIn('▲  Warning       The vfs storage driver', failing.stdout)
        self.assertIn("Fix the failed checks above, then rerun 'zovereign check'.", failing.stdout)

        state = self.state()
        state.update(arch='aarch64', cpus=4, memory=16 * 1024**3)
        state.pop('driver', None)
        self.save(state)
        setup_run = subprocess.run(
            [str(BINARY), '--config-dir', str(self.root / 'config'), 'setup', '--image', 'candidate', '--yes'],
            env=self.env, text=True, capture_output=True,
        )
        self.assertEqual(setup_run.returncode, 0, setup_run.stdout + setup_run.stderr)
        self.assertIn('✓ Ready', setup_run.stdout)
        self.assertNotIn("Next: run 'zovereign up'", setup_run.stdout)

    def test_first_sync_stages_and_wallet_readiness(self):
        state = self.state()
        for runtime, expected in [
            ({'phase': 'checking_database'}, 'Checking existing node data'),
            ({'phase': 'downloading', 'completed_bytes': 1024, 'total_bytes': 2048,
              'bytes_per_second': 1024, 'eta_seconds': 1}, '1 KiB/s · about 1 s left to download'),
            ({'phase': 'verifying'}, 'Verifying the snapshot checksum'),
            ({'phase': 'restoring'}, 'Restoring the snapshot database'),
            ({'phase': 'syncing', 'service': 'ztreamer', 'node': {'blocks': 500, 'estimatedheight': 501},
              'wallet_server_height': 470}, '30 blocks behind Zakura'),
            ({'phase': 'ready', 'compact_block_height': 499}, 'Run `zovereign connect`')]:
            with self.subTest(phase=runtime['phase']):
                state['runtime'] = runtime
                self.save(state)
                self.assertIn(expected, self.human('status').stdout)
                self.assertEqual(json.loads(self.cli('status').stdout)['runtime'], runtime)
        state['containers']['original']['State']['Health']['Status'] = 'starting'
        self.save(state)
        self.assertNotIn('Run `zovereign connect`', self.human('status').stdout)

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'local DockerRootDir disk check runs on Linux')
    def test_check_reports_local_linux_storage_and_skips_vm_or_remote_engines(self):
        state = self.state()
        state.update(
            arch='x86_64',
            cpus=12,
            memory=32 * 1024**3,
            docker_root_dir=str(self.root),
            operating_system='Ubuntu 24.04 LTS',
            kernel_version='6.8.0-generic',
        )
        self.save(state)

        json_run = subprocess.run(
            [str(BINARY), '--config-dir', str(self.root / 'config'), '--json', 'check'],
            env=self.env, text=True, capture_output=True,
        )
        report = json.loads(json_run.stdout)
        self.assertIsInstance(report['storage_free_bytes'], int)
        self.assertIsInstance(report['storage_total_bytes'], int)
        self.assertGreater(report['storage_total_bytes'], 0)
        meets_storage = report['storage_free_bytes'] >= 700 * 1024**3
        self.assertEqual(report['ready'], meets_storage)
        self.assertEqual(json_run.returncode, 0 if meets_storage else 1)

        human_run = subprocess.run(
            [str(BINARY), '--config-dir', str(self.root / 'config'), 'check'],
            env=self.env, text=True, capture_output=True,
        )
        expected_icon = '✓' if meets_storage else '✗'
        self.assertIn(f'{expected_icon}  Storage', human_run.stdout)
        self.assertIn('GiB free of ', human_run.stdout)

        # Docker Desktop VMs and remote SSH engines must not measure the local host disk.
        for overrides in (
            {'operating_system': 'Docker Desktop', 'kernel_version': '7.0.14-linuxkit'},
            {'operating_system': 'Ubuntu 24.04 LTS', 'socket': 'ssh://user@remote-host'},
        ):
            with self.subTest(overrides=overrides):
                state = self.state()
                state.update(
                    arch='x86_64',
                    cpus=12,
                    memory=32 * 1024**3,
                    docker_root_dir=str(self.root),
                    **overrides,
                )
                self.save(state)
                deferred = json.loads(self.cli('check').stdout)
                self.assertIsNone(deferred['storage_free_bytes'])
                self.assertTrue(deferred['ready'])

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'local volume mountpoint fast-path runs on Linux')
    def test_setup_fast_paths_empty_local_linux_volume_and_falls_back_when_nonempty(self):
        fake_bin = self.root / 'fake-bin'
        fake_bin.mkdir()
        df_tool = fake_bin / 'df'
        df_tool.write_text(
            '#!/bin/sh\n'
            'printf "Filesystem 1024-blocks Used Available Capacity Mounted on\\n"\n'
            'printf "/dev/nvme0n1 966439704 62575384 903864320 7%% /var/lib/docker\\n"\n'
        )
        df_tool.chmod(0o755)
        mountpoint = self.root / 'vol-data'
        mountpoint.mkdir()
        env = {**self.env, 'PATH': f"{fake_bin}:{self.env.get('PATH', '')}"}

        def run_up():
            self.fresh_setup()
            state = self.state()
            state.update(
                arch='aarch64',
                cpus=8,
                memory=32 * 1024**3,
                docker_root_dir=str(self.root),
                operating_system='Ubuntu 24.04 LTS',
                kernel_version='6.8.0-generic',
                volume_mountpoint=str(mountpoint),
            )
            self.save(state)
            res = subprocess.run(
                [str(BINARY), '--config-dir', str(self.root / 'config'), '--json',
                 'up', '--image', 'candidate', '--local-image', '--yes'],
                env=env, text=True, capture_output=True,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        # Fresh empty local volume skips the throwaway `docker run --rm` capacity container
        # and does not duplicate preflight `docker info` or `context inspect` calls.
        run_up()
        calls = self.state()['calls']
        self.assertFalse(any(c[0] == 'run' for c in calls), calls)
        self.assertEqual(
            [c for c in calls if c[0] == 'info'],
            [['info', '--format', '{{json .}}']],
            calls,
        )
        self.assertEqual(calls.count(['context', 'inspect']), 1, calls)

        # Pre-existing files in the volume must fall back to container-based `stack.check_volume`.
        (mountpoint / '.network.json').write_text('{"network":"mainnet"}')
        run_up()
        self.assertTrue(any(c[0] == 'run' for c in self.state()['calls']), self.state()['calls'])

    def test_color_controls_and_json_stay_clean(self):
        base_env = {k: v for k, v in self.env.items() if k not in ('NO_COLOR', 'CLICOLOR', 'CLICOLOR_FORCE')}
        state = self.state()
        state.update(arch='x86_64', cpus=12, memory=33547161600)
        self.save(state)

        piped = subprocess.run(
            [str(BINARY), '--config-dir', str(self.root / 'config'), 'check'],
            env=base_env, text=True, capture_output=True,
        )
        self.assertEqual(piped.returncode, 0, piped.stdout + piped.stderr)
        self.assertNotIn('\x1b[', piped.stdout)

        forced = subprocess.run(
            [str(BINARY), '--config-dir', str(self.root / 'config'), '--color', 'always', 'check'],
            env=base_env, text=True, capture_output=True,
        )
        self.assertEqual(forced.returncode, 0, forced.stdout + forced.stderr)
        self.assertIn('\x1b[1;32mReady\x1b[0m', forced.stdout)
        self.assertIn('\x1b[1mDocker      \x1b[0m', forced.stdout)
        self.assertIn('\x1b[1mStorage     \x1b[0m', forced.stdout)

        env_forced = subprocess.run(
            [str(BINARY), '--config-dir', str(self.root / 'config'), 'check'],
            env={**base_env, 'CLICOLOR_FORCE': '1'}, text=True, capture_output=True,
        )
        self.assertEqual(env_forced.returncode, 0, env_forced.stdout + env_forced.stderr)
        self.assertIn('\x1b[1;32mReady\x1b[0m', env_forced.stdout)

        no_color = subprocess.run(
            [str(BINARY), '--config-dir', str(self.root / 'config'), 'check'],
            env={**base_env, 'CLICOLOR_FORCE': '1', 'NO_COLOR': '1'}, text=True, capture_output=True,
        )
        self.assertEqual(no_color.returncode, 0, no_color.stdout + no_color.stderr)
        self.assertNotIn('\x1b[', no_color.stdout)

        never = subprocess.run(
            [str(BINARY), '--config-dir', str(self.root / 'config'), '--color', 'never', 'check'],
            env={**base_env, 'CLICOLOR_FORCE': '1'}, text=True, capture_output=True,
        )
        self.assertEqual(never.returncode, 0, never.stdout + never.stderr)
        self.assertNotIn('\x1b[', never.stdout)

        json_with_color = subprocess.run(
            [str(BINARY), '--config-dir', str(self.root / 'config'), '--json', '--color', 'always', 'check'],
            env={**base_env, 'CLICOLOR_FORCE': '1'}, text=True, capture_output=True,
        )
        self.assertEqual(json_with_color.returncode, 0, json_with_color.stdout + json_with_color.stderr)
        self.assertNotIn('\x1b[', json_with_color.stdout)
        self.assertTrue(json.loads(json_with_color.stdout)['ready'])

        colored_status = subprocess.run(
            [str(BINARY), '--config-dir', str(self.root / 'config'), '--color', 'always', 'status'],
            env=base_env, text=True, capture_output=True,
        )
        self.assertEqual(colored_status.returncode, 0, colored_status.stdout + colored_status.stderr)
        self.assertIn('\x1b[1;32mReady\x1b[0m', colored_status.stdout)
        self.assertIn('\x1b[1;32mhealthy\x1b[0m', colored_status.stdout)

        colored_error = subprocess.run(
            [str(BINARY), '--config-dir', str(self.root / 'missing-config'), '--color', 'always', 'status'],
            env=base_env, text=True, capture_output=True,
        )
        self.assertNotEqual(colored_error.returncode, 0)
        self.assertIn('\x1b[1;31mError:\x1b[0m', colored_error.stderr)

    def test_short_subcommand_typo_suggests_up(self):
        for typo in ('uo', 'ip', 'pu', 'UP'):
            r = subprocess.run([str(BINARY), typo], env=self.env, text=True, capture_output=True)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("tip: a similar subcommand exists: 'up'", r.stderr)

        unknown = subprocess.run([str(BINARY), 'xyz'], env=self.env, text=True, capture_output=True)
        self.assertEqual(unknown.returncode, 2, unknown.stdout + unknown.stderr)
        self.assertNotIn('similar subcommand', unknown.stderr)

    def test_up_detach_returns_immediately_and_foreground_pty_detaches_cleanly(self):
        self.fresh_setup()
        detached = self.human('up', '-d', '--local-image', '--image', 'candidate', '--yes')
        self.assertIn('Started (Detached)', detached.stdout)
        self.assertIn('Running in detached mode', detached.stdout)
        self.assertTrue(self.state()['containers']['replacement']['State']['Running'])

        if os.name != 'posix':
            return
        import pty
        import select
        import signal
        import time

        self.fresh_setup()
        state = self.state()
        state['runtime'] = {
            'phase': 'downloading',
            'completed_bytes': 150 * 1024**3,
            'total_bytes': 300 * 1024**3,
            'bytes_per_second': 48 * 1024**2,
            'eta_seconds': 3200,
        }
        self.save(state)

        master, slave = pty.openpty()
        proc = subprocess.Popen(
            [str(BINARY), '--config-dir', str(self.root / 'config'),
             'up', '--local-image', '--image', 'candidate', '--yes'],
            env=self.env, stdin=slave, stdout=slave, stderr=slave,
            close_fds=True, start_new_session=True,
        )
        os.close(slave)
        output = b''
        sent_ctrl_c = False
        deadline = time.time() + 10
        try:
            while time.time() < deadline:
                ready, _, _ = select.select([master], [], [], 0.2)
                if ready:
                    try:
                        chunk = os.read(master, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    output += chunk
                    if not sent_ctrl_c and b'Press Ctrl+C to detach' in output:
                        proc.send_signal(signal.SIGINT)
                        sent_ctrl_c = True
                if proc.poll() is not None:
                    break
            proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            os.close(master)
        text = output.decode('utf-8', errors='replace')
        self.assertTrue(sent_ctrl_c, text)
        self.assertEqual(proc.returncode, 0, text)
        self.assertIn('50.0%', text)
        self.assertIn('Detached.', text)
        self.assertIn('\x1b[?25h', text)
        self.assertTrue(self.state()['containers']['replacement']['State']['Running'])

if __name__=='__main__':unittest.main()
