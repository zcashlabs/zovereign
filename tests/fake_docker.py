#!/usr/bin/env python3
"""Stateful Docker boundary for CLI workflow tests. Never invokes Docker."""
import json
import os
from pathlib import Path
import sys
p = Path(os.environ['FAKE_DOCKER_STATE'])
s = json.loads(p.read_text())
a = sys.argv[1:]
if a[:1] == ['--context']: a = a[2:]
s.setdefault('calls', []).append(a)
s.setdefault('locales', []).append({key: os.environ.get(key) for key in ('LANG', 'LC_ALL')})
def finish(value=None, error=None):
    p.write_text(json.dumps(s))
    if error:
        print(error, file=sys.stderr)
        raise SystemExit(1)
    if value is not None: print(json.dumps(value) if not isinstance(value, str) else value)
    raise SystemExit(0)
def port_spec(spec):
    """Docker's -p forms: [IP:]HOST:CONTAINER[/PROTO], with IPv6 addresses in brackets."""
    if spec.startswith('['):
        ip, rest = spec[1:].split(']:', 1)
        host, port = rest.split(':', 1)
    elif spec.count(':') == 2:
        ip, host, port = spec.split(':')
    else:
        ip, (host, port) = '', spec.split(':')
    return ip, host, port if '/' in port else port + '/tcp'
def find(name):
    return next((c for c in s['containers'].values() if c['Id'] == name or c['Name'].lstrip('/') == name), None)
if a[0] == 'exec' and 'stack.status(' in a[-1] and 'runtime' in s: finish(s['runtime'])
if a == ['context','show']: finish('fake-vm')
if a[:2] == ['context', 'inspect']:
    finish([{'Endpoints': {'docker': {'Host': s.get('socket', 'unix:///var/run/docker.sock')}}}])
if a[:2] == ['network', 'inspect']:
    finish([{'Driver': s.get('network_driver', 'bridge'), 'Options': s.get('network_options', {})}])
if a[0] == 'info':
    if s.get('info_error'): finish(error=s['info_error'])
    info = {'ID': s.get('engine', 'vm-1'), 'OSType': s.get('os', 'linux'), 'Architecture': s.get('arch', 'aarch64'), 'NCPU': s.get('cpus', 4), 'MemTotal': s.get('memory', 16*1024**3)}
    if 'driver' in s:
        info['Driver'] = s['driver']
    if 'docker_root_dir' in s:
        info['DockerRootDir'] = s['docker_root_dir']
    if 'operating_system' in s:
        info['OperatingSystem'] = s['operating_system']
    if 'kernel_version' in s:
        info['KernelVersion'] = s['kernel_version']
    finish(info)
if a[:2] == ['container','inspect']:
    if s.get('inspect_errors', {}).get('container'): finish(error=s['inspect_errors']['container'])
    c = find(a[2]); finish([c] if c else None, None if c else f'Error: No such container: {a[2]}')
if a[:2] == ['image','inspect']:
    if s.get('inspect_errors', {}).get('image'): finish(error=s['inspect_errors']['image'])
    i = s['images'].get(a[2]); finish([i] if i else None, None if i else f'Error response from daemon: No such image: {a[2]}')
if a[0] == 'pull':
    if s.get('fail_pull'): finish(error='injected registry failure')
    if a[1] in s.get('registry_images', {}):
        import copy
        image = s['registry_images'][a[1]]
        s['images'][a[1]] = copy.deepcopy(image)
        s['images'][image['Id']] = copy.deepcopy(image)
    finish('pulled')
if a[:2] == ['volume','inspect']:
    vol = {'Name': a[2], 'Driver': s.get('volume_driver', 'local')}
    if 'volume_mountpoint' in s:
        vol['Mountpoint'] = s['volume_mountpoint']
    finish([vol])
if a[0] == 'ps' and '-aq' in a: finish('')
if a[0] == 'run' and a[-1] in ('copy','check'):
    if a[-1]=='copy' and s.get('copy_error'): finish(error='injected copy interruption')
    finish({'sufficient_space': s.get('migration_space', True), 'required_bytes':200, 'available_bytes':500})
if a[:2] == ['volume','create']: finish(a[2])
if a[0] == 'run': finish({'free_bytes':s.get('free_bytes',800*1024**3),'cpu_compatible':True,'total_bytes':1024**4})
if a[0] in ('start','stop','restart'):
    c = find(a[-1])
    if a[0] == 'start' and s.get('start_error'): finish(error=s['start_error'])
    if s.get('fail_start') and a[0]=='start': finish(error='injected start failure')
    if not c: finish(error='No such container')
    c['State']['Running'] = a[0] != 'stop'
    c['State']['Status'] = 'running' if c['State']['Running'] else 'exited'
    finish(c['Id'])
if a[0] == 'update':
    c = find(a[-1]); c['HostConfig']['RestartPolicy']['Name'] = a[a.index('--restart')+1]; finish(c['Id'])
if a[0] == 'rename':
    c = find(a[1]); c['Name'] = '/' + a[2]; finish('')
if a[0] == 'create':
    if s.get('fail_create'): finish(error='injected creation failure')
    import copy
    c = copy.deepcopy(next(iter(s['containers'].values()),s['template']))
    # Each created container keeps its own identity, so several changes can be followed.
    new_id, n = 'replacement', 1
    while new_id in s['containers']:
        n += 1
        new_id = f'replacement-{n}'
    c.update(Id=new_id, Name='/'+a[a.index('--name')+1], Image=a[-1])
    c['Config'] = copy.deepcopy(s['images'][a[-1]]['Config'])
    for value in (a[n+1] for n,v in enumerate(a) if v=='-e'):
        if value not in c['Config']['Env']:
            c['Config']['Env'].append(value)
    if '-p' in a:
        c['HostConfig']['PortBindings'] = {}
        for spec in (a[n+1] for n,v in enumerate(a) if v=='-p'):
            ip, host, port = port_spec(spec)
            c['HostConfig']['PortBindings'].setdefault(port, []).append({'HostIp': ip, 'HostPort': host})
    c['Mounts'] = []
    for mount in (a[n+1] for n,v in enumerate(a) if v=='--mount'):
        spec = dict(part.split('=',1) for part in mount.split(',') if '=' in part)
        c['Mounts'].append({'Type':spec['type'],'Name':spec['src'],'Destination':spec['dst'],'RW':'readonly' not in mount})
    c['State'] = {'Running':False,'Status':'created'}
    c['HostConfig']['RestartPolicy']['Name'] = 'unless-stopped'
    s['containers'][new_id] = c
    finish(new_id)
if a[0] == 'exec':
    if a[-1] == 'health': finish('Healthy: compact block 120', error=s.get('health_error'))
    if a[-1] == 'address-history':
        if s.get('address_history') == 'old-image':
            # stack.py before the address history check knows only these modes.
            finish(error='usage: stack.py run|health|status')
        report = s.get('address_history', {'ok': True, 'tip': 120, 'checked': [{'height': 100, 'address': 't1test', 'txid': 'aa'}]})
        p.write_text(json.dumps(s))
        print(json.dumps(report))
        raise SystemExit(0 if report.get('ok') else 1)
    if 'disk_usage' in a[-1]: finish({'free_bytes':s.get('volume_free_bytes',800*1024**3),'cpu_compatible':True,'total_bytes':1024**4})
    finish({'phase':'ready','compact_block_height':120})
if a[0] == 'logs':
    if s.get('log_stderr'): print(s['log_stderr'], file=sys.stderr)
    finish(s.get('log_stdout', 'retained databases'))
if a[0] == 'stats': finish({'CPUPerc':'4%','MemUsage':'1GiB / 16GiB','NetIO':'2MB / 3MB','BlockIO':'4GB / 5GB'})
if a[0] == 'rm':
    c=find(a[-1]); del s['containers'][c['Id']]; finish('removed container only')
finish(error='Unimplemented fake Docker command: '+repr(a))
