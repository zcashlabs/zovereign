/** Run with the bundled Node.js runtime. Starts a disposable native THS Regtest with manual mining. */
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdtemp, mkdir, symlink, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { resolve, join, dirname, delimiter } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { createHash } from 'node:crypto';
import { createRequire } from 'node:module';

const bundle = resolve(process.env.ZOVEREIGN_TEST_WALLET_BUNDLE);
const root = await mkdtemp(join(tmpdir(), 'zovereign-payment-test-'));
const sdk = join(bundle, 'node_modules/@zcashlabs/zcash.js/dist/src');
const { parseZec } = await import(pathToFileURL(join(sdk, 'index.js')));
const { withTestTHS } = await import(pathToFileURL(join(sdk, 'testing.js')));
const grpc = createRequire(join(bundle, 'package.json'))('@grpc/grpc-js');
const profiles = join(root, 'profiles');
const testBundle = join(root, 'bundle');
const driver = fileURLToPath(new URL('./wallet_payment_terminal.py', import.meta.url));

function cli(args, options = {}) {
  const child = spawn('python3', [driver], { env: { ...process.env, ZOVEREIGN_TEST_PROFILES: profiles,
    ZOVEREIGN_DEV_WALLET_BUNDLE: testBundle }, stdio: ['pipe', 'pipe', 'inherit'] });
  child.stdin.end(JSON.stringify({ args, ...options }));
  return new Promise((done, fail) => {
    let out = '';
    child.stdout.on('data', data => { out += data; });
    child.on('error', fail);
    child.on('close', code => {
      if (code !== 0) return fail(Error('CLI fixture failed for ' + args[0]));
      try { done(JSON.parse(out)); } catch (error) { fail(error); }
    });
  });
}

// Compare the actual CLI outputs on both sides of a mined transfer, including the reviewed fee.
async function transfer(ths, sender, receiver, amount, memo) {
  const call = async (profile, args, options = {}) => cli(args, { profile, ...options });
  const destination = (await call(receiver, ['address'])).value.address;
  const balance = async profile => BigInt((await call(profile, ['balance'])).value.amounts.total);
  const senderBefore = await balance(sender);
  const receiverBefore = await balance(receiver);
  const sent = await call(sender, ['send', destination, amount, '--memo'], { decision: 'approve', memo });
  const [review] = sent.reviews;
  const outputs = review.steps.flatMap(step => step.outputs).filter(out => out.kind === 'payment');
  assert.equal(outputs.length, 1);
  assert.equal(outputs[0].recipient, destination);
  assert.equal(outputs[0].amountZEC, amount);
  assert.equal(outputs[0].memo?.text, memo);

  await ths.produceBlock(5);
  await call(sender, ['sync']);
  await call(receiver, ['sync']);
  const receipt = (await call(sender, ['resume', review.operationId])).value.payment;
  assert.equal(receipt.steps.length, 1);
  const [{ txid, observation }] = receipt.steps;
  assert.equal(observation.state, 'mined');
  const value = parseZec(amount);
  const fee = parseZec(review.totalFeeZEC);
  assert.ok(fee > 0n);
  assert.equal(await balance(sender), senderBefore - value - fee);
  assert.equal(await balance(receiver), receiverBefore + value);
  for (const [profile, delta] of [[sender, -value - fee], [receiver, value]]) {
    const history = (await call(profile, ['history'])).value.items.filter(entry => entry.txid === txid);
    assert.equal(history.length, 1, 'exactly one matching transaction in ' + profile);
    assert.equal(BigInt(history[0].balanceDelta), delta);
    assert.equal(history[0].minedHeight, observation.inclusion.height);
  }
  return txid;
}

async function verifyReceivingWallet(ths, endpoint, payerAddress, hooks) {
  const receiver = args => cli(args, { profile: 'receiver' });
  const opened = (await receiver(['init', '--endpoint', endpoint])).value;
  const address = (await receiver(['address'])).value.address;
  assert.notEqual(address, payerAddress);
  // Give the new account blocks to scan after its birthday before expecting amounts.
  await ths.produceBlock(3);
  await receiver(['sync']);
  assert.equal((await receiver(['balance'])).value.amounts.total, '0');

  const before = hooks.attempts.length;
  const unfunded = await cli(['send', payerAddress, '1'], { profile: 'receiver', success: false });
  assert.match(unfunded.value.error, /INSUFFICIENT_FUNDS/);
  assert.equal(hooks.attempts.length, before, 'an unfunded wallet must not broadcast');
  const incoming = await transfer(ths, 'payer', 'receiver', '0.00345678', 'first receipt');
  const outgoing = await transfer(ths, 'receiver', 'payer', '0.001', 'return payment');
  assert.notEqual(incoming, outgoing);
  assert.equal(hooks.attempts.length, before + 2, 'one broadcast per approved transfer');

  const remaining = (await receiver(['balance'])).value.amounts.total;
  assert.ok(BigInt(remaining) > 0n);
  const minedHistory = items => items.map(({ txid, minedHeight, balanceDelta }) => ({ txid, minedHeight, balanceDelta }))
    .sort((a, b) => a.txid.localeCompare(b.txid));
  const originalHistory = minedHistory((await receiver(['history'])).value.items);
  assert.deepEqual(originalHistory.map(item => item.txid), [incoming, outgoing].sort());
  const backup = join(profiles, 'receiver', 'profile', 'recovery.age');
  for (const [profile, scan] of [['restored-birthday', ['--birthday', String(opened.birthday)]],
                                 ['restored-full', ['--full-scan']]]) {
    const restored = (args, options = {}) => cli(args, { profile, password: 'new disposable password', ...options });
    const args = ['restore', '--endpoint', endpoint, ...scan, '--backup', backup];
    if (profile === 'restored-birthday') {
      const rejected = await restored(args, { backupPassword: 'incorrect', success: false });
      assert.match(rejected.value.error, /original backup passphrase/i);
    }
    await restored(args);
    assert.equal((await restored(['address'])).value.address, address);
    await restored(['sync']);
    assert.equal((await restored(['balance'])).value.amounts.total, remaining);
    const items = (await restored(['history'])).value.items;
    assert.deepEqual(minedHistory(items), originalHistory);
    console.log('Passed funded wallet recovery with ' + scan[0] + ': address, balance, and both mined transactions');
  }
  console.log('Passed two-wallet send and receive, exact balances and fees, mined history, return payment and funded backup restore');
}

function encodeVarint(value) {
  const bytes = [];
  let n = BigInt(value);
  while (n >= 0x80n) { bytes.push(Number((n & 0x7fn) | 0x80n)); n >>= 7n; }
  bytes.push(Number(n));
  return Buffer.from(bytes);
}

function encodeString(tag, text) {
  const value = Buffer.from(text, 'utf8');
  return Buffer.concat([Buffer.from([tag]), encodeVarint(value.length), value]);
}

function decodeBlockId(buf) {
  let i = 0, height = 0n, hash = Buffer.alloc(0);
  while (i < buf.length) {
    const tag = buf[i++];
    const wireType = tag & 7, field = tag >> 3;
    if (wireType === 0) {
      let shift = 0n, val = 0n;
      while (i < buf.length) {
        const b = buf[i++];
        val |= BigInt(b & 0x7f) << shift;
        if ((b & 0x80) === 0) break;
        shift += 7n;
      }
      if (field === 1) height = val;
    } else if (wireType === 2) {
      let shift = 0, len = 0;
      while (i < buf.length) {
        const b = buf[i++];
        len |= (b & 0x7f) << shift;
        if ((b & 0x80) === 0) break;
        shift += 7;
      }
      const slice = buf.subarray(i, i + len);
      i += len;
      if (field === 2) hash = slice;
    } else {
      break;
    }
  }
  return { height, hash };
}

// A loopback gRPC relay can drop one SendTransaction before dispatch or after node acceptance.
// Hash the wire request to prove an explicit retry preserves the finalized transaction bytes.
async function relay(target, ths) {
  assert.equal(new URL(target).hostname, '127.0.0.1');
  const destination = new grpc.Client(new URL(target).host, grpc.credentials.createInsecure());
  const service = {}, handlers = {}, server = new grpc.Server();
  const wire = buffer => buffer;
  const stream = new Set(['GetSubtreeRoots', 'GetBlockRange', 'GetTaddressTransactions', 'GetMempoolStream']);
  const hooks = { drop: '', attempts: [] };
  for (const method of ['GetLatestBlock', 'GetLightdInfo', 'GetTransaction', 'GetAddressUtxos', 'GetTaddressBalance',
    'GetTreeState', 'SendTransaction', ...stream]) {
    const path = '/cash.z.wallet.sdk.rpc.CompactTxStreamer/' + method;
    service[method] = { path, requestStream: false, responseStream: stream.has(method), requestSerialize: wire,
      requestDeserialize: wire, responseSerialize: wire, responseDeserialize: wire };
    handlers[method] = (call, reply) => {
      if (process.env.ZOVEREIGN_TEST_TRACE) console.error(method);
      if (stream.has(method)) {
        const response = destination.makeServerStreamRequest(path, wire, wire, call.request);
        call.once('cancelled', () => response.cancel());
        response.on('error', err => call.destroy(err)).pipe(call);
        return;
      }
      let drop = '';
      if (method === 'SendTransaction') {
        hooks.attempts.push(createHash('sha256').update(call.request).digest('hex'));
        drop = hooks.drop; hooks.drop = '';
      }
      const unavailable = { code: grpc.status.UNAVAILABLE, details: 'Regtest test interruption' };
      if (drop === 'before') return reply(unavailable);
      destination.makeUnaryRequest(path, wire, wire, call.request,
        (err, body) => {
          if (err && process.env.ZOVEREIGN_TEST_TRACE) console.error(method, err.code, err.details);
          if (err && method === 'GetTreeState') {
            const { height, hash } = decodeBlockId(call.request);
            if (height === 0n && (err.code === grpc.status.INVALID_ARGUMENT || /treestate/i.test(err.details || ''))) {
              // ztreamer serves an empty Sapling tree state at SaplingActivation - 1 (height 0 on Regtest);
              // emulate that when THS's bundled lightwalletd rejects empty pre-Sapling trees (by height 0 or genesis hash).
              ths.rpc('z_gettreestate', ['0']).then(state => {
                const expectedHash = state.hash || '';
                if (hash.length > 0) {
                  const fwd = hash.toString('hex');
                  const rev = Buffer.from(hash).reverse().toString('hex');
                  if (fwd !== expectedHash && rev !== expectedHash) return reply(err, body);
                }
                const parts = [
                  encodeString(0x0a, state.network || 'regtest'),
                  encodeString(0x1a, expectedHash),
                  Buffer.from([0x20]), encodeVarint(state.time || 0),
                ];
                const sapling = state.sapling?.commitments?.finalState || '';
                const orchard = state.orchard?.commitments?.finalState || '';
                if (sapling) parts.push(encodeString(0x2a, sapling));
                if (orchard) parts.push(encodeString(0x32, orchard));
                reply(null, Buffer.concat(parts));
              }, () => reply(err, body));
              return;
            }
          }
          if (drop === 'after') reply(unavailable); else reply(err, body);
        });
    };
  }
  server.addService(service, handlers);
  const port = await new Promise((ok, fail) => server.bindAsync('127.0.0.1:0', grpc.ServerCredentials.createInsecure(),
    (error, value) => error ? fail(error) : ok(value)));
  return { endpoint: 'http://127.0.0.1:' + port, hooks, close() { destination.close(); server.forceShutdown(); } };
}

try {
  await mkdir(profiles);
  await mkdir(join(testBundle, 'dist'), { recursive: true });
  await symlink(join(bundle, 'bin'), join(testBundle, 'bin'));
  await writeFile(join(testBundle, 'VERSION'), 'dev\n');
  await writeFile(join(testBundle, 'package.json'), '{"type":"module"}');
  // SDK 0.1.3 still passes --native, removed in THS 0.5 when native became the default.
  const adapter = join(root, 'ths-native');
  await writeFile(adapter, "#!/usr/bin/env python3\nimport os,sys\nos.execv(os.environ['THS_BINARY'], ['ths', *[a for a in sys.argv[1:] if a != '--native']])\n", {mode: 0o700});
  await withTestTHS(async ths => {
    const config = ths.config();
    const sdkUrl = pathToFileURL(join(sdk, 'index.js')).href;
    const serviceUrl = pathToFileURL(join(bundle, 'dist/service.js')).href;
    // Only the temporary test entry selects Regtest. The release entry always selects mainnet.
    await writeFile(join(testBundle, 'dist/helper.js'), [
      'import { defineNetwork, encodeNetworkParameters } from ' + JSON.stringify(sdkUrl) + ';',
      'import { serve } from ' + JSON.stringify(serviceUrl) + ';',
      'await serve(await defineNetwork({ identity:' + JSON.stringify(config.instance) + ',genesisHash:' +
        JSON.stringify(config.genesisHash) + ", ...encodeNetworkParameters({encoding:'regtest',Overwinter:1,Sapling:1,Blossom:1,Heartwood:1,Canopy:1,Nu5:1,Nu6:1,Nu6_1:1,Nu6_2:1,Nu6_3:1,Nu7:1})}), process.argv[1].endsWith('payment-helper.js'));",
    ].join('\n'));
    await symlink('helper.js', join(testBundle, 'dist/payment-helper.js'));
    if (process.env.ZOVEREIGN_WALLET_TEST_MODE === 'interactive') {
      // The shell, these profiles and this Regtest helper live only in this disposable test.
      console.log('Disposable wallet Regtest. ENDPOINT, ALICE, BOB and REGTEST_NAME are set. Type exit to finish.');
      const shell = spawn('/bin/bash', ['--noprofile', '--norc', '-i'], {
        stdio: 'inherit', cwd: root,
        env: { ...process.env, PATH: [dirname(process.env.ZOVEREIGN_TEST_BINARY), dirname(process.env.THS_BINARY), process.env.PATH].join(delimiter), ZOVEREIGN_DEV_WALLET_BUNDLE: testBundle,
          REGTEST_NAME: config.instance, ENDPOINT: config.lightwalletd, ALICE: join(profiles, 'alice'),
          BOB: join(profiles, 'bob'), HISTFILE: '/dev/null', PS1: 'wallet-regtest> ' },
      });
      await new Promise((done, fail) => {
        shell.on('error', fail);
        shell.on('exit', (code, signal) => code === 0 ? done() : fail(Error('Regtest shell exited: ' + (signal ?? code))));
      });
      return;
    }
    const proxy = await relay(config.lightwalletd, ths);
    try {
      await ths.produceBlock(3);
      const birthday = await ths.rpc('getblockcount');
      await cli(['restore', '--birthday', String(birthday), '--endpoint', proxy.endpoint]);
      await cli(['sync']);
      const address = (await cli(['address'])).value.address;
      const publicAddress = (await cli(['address', '--transparent'])).value.address;
      await ths.fundAddress(address, 5_000_000n, { idempotencyKey: 'fund-private-regtest' });
      await ths.produceBlock(5);
      await cli(['sync']);
      const amount = '0.002';
      const cancelled = await cli(['send', publicAddress, amount, '--yes'], {decision: ''});
      assert.equal(cancelled.value.payment.phase, 'abandoned');
      assert.equal(cancelled.reviews[0].steps[0].outputs.find(o => o.kind === 'payment').receiverPool, 'transparent');
      assert.equal(proxy.hooks.attempts.length, 0);
      // Terminate both the CLI and its private helper while waiting at the unsigned review.
      const interrupted = await cli(['send', publicAddress, amount], {decision: '', crash: true});
      const unsigned = interrupted.reviews[0].operationId;
      assert.ok((await cli(['resume'])).value.operations.some(s => s.operationId === unsigned));
      assert.equal((await cli(['resume', unsigned])).value.payment.steps.some(s => s.txid), false);
      await cli(['send', publicAddress, amount], { success: false });
      assert.equal((await cli(['resume', unsigned, '--abandon'], {decision: 'approve'})).value.payment.phase, 'abandoned');
      assert.equal(proxy.hooks.attempts.length, 0);
      // Fund an owned public receiver by sending from the same test account.
      proxy.hooks.drop = 'after';
      const sent = await cli(['send', publicAddress, amount], { decision: 'approve' });
      const op = sent.reviews[0].operationId;
      assert.equal(proxy.hooks.attempts.length, 1);
      const seen = (await cli(['resume', op])).value.payment;
      assert.ok(seen.steps[0].txid);
      assert.equal(seen.steps[0].observation.state, 'mempool');
      assert.equal((await cli(['resume', seen.steps[0].txid])).value.payment.operationId, op);
      await cli(['resume', op, '--retry'], { success: false });
      await ths.produceBlock(5);
      await cli(['sync']);
      assert.equal((await cli(['resume', op])).value.payment.steps[0].observation.state, 'mined');
      assert.equal(proxy.hooks.attempts.length, 1);

      proxy.hooks.drop = 'before';
      const shielding = await cli(['shield'], {decision: 'approve'});
      const shieldId = shielding.reviews[0].operationId;
      assert.ok(shielding.reviews[0].steps.some(step => step.inputs.some(i => i.pool === 'transparent')));
      assert.equal(proxy.hooks.attempts.length, 2);
      const txid = (await cli(['resume', shieldId])).value.payment.steps[0].txid;
      const retry = await cli(['resume', shieldId, '--retry'], { decision: 'approve' });
      assert.equal(retry.value.payment.steps[0].txid, txid);
      assert.equal(proxy.hooks.attempts.length, 3);
      assert.equal(proxy.hooks.attempts[1], proxy.hooks.attempts[2]);
      await ths.produceBlock(5);
      await cli(['sync']);
      assert.equal((await cli(['balance'])).value.amounts.transparent.regular.total, '0');
      assert.equal((await cli(['resume', shieldId])).value.payment.steps[0].observation.state, 'mined');

      await cli(['send', address, '0.000000001'], {success: false});
      await cli(['send', 'zcash:' + address + '?amount=0.01&amount.1=0.02'], {success: false});
      assert.equal(proxy.hooks.attempts.length, 3);
      await verifyReceivingWallet(ths, proxy.endpoint, address, proxy.hooks);
      const beforeMemo = proxy.hooks.attempts.length;
      const uri = 'zcash:' + address + '?amount=0.001&memo=' + Buffer.from('regtest memo').toString('base64url');
      const memoSend = await cli(['send', uri, '--request-id', 'repeatable-memo-payment'], {decision:'approve'});
      await ths.produceBlock(2); await cli(['sync']);
      const receipt = (await cli(['resume', memoSend.reviews[0].operationId])).value.payment;
      assert.equal(receipt.steps[0].observation.state, 'mined');
      assert.ok(memoSend.reviews[0].steps.flatMap(step => step.outputs).some(out => out.memo?.text === 'regtest memo'));
      const walletHistory = (await cli(['history'])).value.items;
      assert.ok(walletHistory.some(entry => entry.txid === receipt.steps[0].txid));
      await cli(['send', uri, '--request-id', 'repeatable-memo-payment'], {success: false});
      const oldHeight = receipt.steps[0].observation.inclusion.height;
      const oldBlock = await ths.rpc('getblockhash', [oldHeight]);
      await ths.reorg(2, {keepTransactions: true});
      const replacement = await ths.rpc('getblockhash', [oldHeight]);
      assert.notEqual(replacement, oldBlock);
      const refreshed = (await cli(['resume', receipt.operationId])).value.payment.steps[0];
      assert.equal(refreshed.txid, receipt.steps[0].txid);
      assert.ok(['mined', 'mempool', 'offMainChain', 'notSeen'].includes(refreshed.observation.state));
      if (refreshed.observation.state === 'mined') {
        const block = await ths.rpc('getblock', [await ths.rpc('getblockhash', [refreshed.observation.inclusion.height]), 1]);
        assert.ok(block.tx.includes(refreshed.txid));
      }
      assert.equal(proxy.hooks.attempts.length, beforeMemo + 1);
      console.log('Passed chain reorganization, idempotency, funded send, decline, shielding, memo, journal reopen, lost response and exact-byte retry on Regtest');
    } finally { proxy.close(); }
  }, { executable: adapter, runtimeDir: process.env.THS_RUNTIME_DIR, timeoutMs: 180_000 });
} finally { await rm(root, {recursive:true,force:true}); }
