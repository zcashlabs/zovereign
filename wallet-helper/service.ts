import { accountIndex, blockHash, diversifierIndex, createLightClient, createWalletClient, isZcashError, resolveBirthday } from '@zcashlabs/zcash.js';
import type { BuiltinNetwork, Network, WalletClient } from '@zcashlabs/zcash.js';
import { listPayments, payment, PaymentError, shieldPolicy } from './payments.js';
import type { Approve, PaymentAction } from './payments.js';
import { createInterface } from 'node:readline';
import { readFileSync } from 'node:fs';

interface Request {
  protocol: 1;
  action: 'tip' | 'init' | 'restore' | 'watch' | 'sync' | 'address' | 'balance' | 'history' | 'probe' | 'transparentAddress' | 'payment';
  payment?: PaymentAction;
  endpoint: string;
  db: string;
  key: string;
  secret?: string;
  birthday?: number;
  height?: number;
  hash?: string;
}

function emit(type: string, data: unknown) {
  process.stdout.write(JSON.stringify({ type, data }, (_, value) =>
    typeof value === 'bigint' ? value.toString() : value) + '\n');
}

async function sync(wallet: WalletClient, input: Request) {
  const target = input.height !== undefined && input.hash !== undefined
    ? { height: input.height, hash: blockHash(input.hash) } : undefined;
  // Reading local status reports the one finite scan without starting a second background scan.
  let reporting: Promise<void> | undefined;
  let lastHeight: number | null = null;
  const timer = setInterval(() => {
    if (reporting) return;
    reporting = wallet.getSyncStatus().then(({ scan }) => {
      if (scan.fullyScannedHeight !== lastHeight) {
        lastHeight = scan.fullyScannedHeight;
        emit('progress', { height: lastHeight });
      }
    }).catch(() => {}).finally(() => { reporting = undefined; });
  }, 1000);
  try {
    const status = await wallet.sync(target ? { target } : {});
    if (!status.targetReached) throw new Error('incomplete');
    return { target: status.target, scan: status.scan };
  } finally {
    clearInterval(timer);
    await reporting;
  }
}

async function execute(input: Request, network: Network | BuiltinNetwork, approve?: Approve) {
  if (input.protocol !== 1) throw new Error('protocol');
  if (input.action === 'tip') {
    const light = await createLightClient(input.endpoint, { network });
    const { height, hash } = await light.getTip();
    return { height, hash };
  }
  if (!/^[0-9a-f]{64}$/.test(input.key)) throw new Error('protocol');
  const encryptionKey = Buffer.from(input.key, 'hex');
  input.key = '';
  const wallet = await createWalletClient(input.endpoint, {
    network,
    ...(input.action === 'payment' && input.payment?.kind === 'shield' ? {transactionPolicy: shieldPolicy} : {}),
    storage: { kind: 'node-filesystem', path: input.db, encryptionKey },
  }).finally(() => encryptionKey.fill(0));
  try {
    if (['init', 'watch', 'restore'].includes(input.action)) {
      if ((await wallet.accounts.list()).length || !input.secret) throw new Error('account');
      if (input.action === 'init') await sync(wallet, input);
      const birthday = input.birthday === undefined ? 'fullScan' : await resolveBirthday({
        light: await createLightClient(input.endpoint, { network }), firstScanHeight: input.birthday,
      });
      if (input.action === 'watch') {
        const record = await wallet.accounts.import({ viewingKey: input.secret, viewOnly: true, birthday });
        return { id: record.id, birthday: record.birthdayHeight, viewOnly: record.viewOnly };
      }
      const mnemonic = Buffer.from(input.secret, 'utf8');
      delete input.secret;
      try {
        const { account, signer } = input.action === 'init'
          ? await wallet.accounts.create({ mnemonic })
          : await wallet.accounts.import({ mnemonic, accountIndex: accountIndex(0), birthday });
        await signer.dispose();
        return { id: account.id, birthday: account.birthdayHeight, viewOnly: account.viewOnly };
      } finally { mnemonic.fill(0); }
    }
    const accounts = await wallet.accounts.list();
    if (accounts.length !== 1) throw new Error('account');
    const accountId = accounts[0].id;
    switch (input.action) {
      case 'sync': return await sync(wallet, input).then(async result => ({
        ...result, balance: await wallet.getBalance({ accountId }),
      }));
      case 'address': {
        const request = { format: 'unified', transparent: 'omit', sapling: 'omit', ironwood: 'require' } as const;
        // Keep the shielded address outside the SDK's low-index transparent address allocation.
        // Read an issued address before calling at(), which records a new exposure.
        const index = diversifierIndex(1n << 32n);
        const existing = (await wallet.addresses.list({ accountId })).find(record => record.index === index);
        if (existing && !existing.intendedPools.every(pool => pool === 'ironwood')) throw new Error('address policy');
        const record = existing ?? await wallet.addresses.at({ accountId, index, request });
        return { address: record.address };
      }
      case 'transparentAddress': {
        const request = { format: 'transparent' } as const;
        return { address: await wallet.addresses.current({ accountId, request }) ??
          (await wallet.addresses.next({ accountId, request })).address, privacy: 'public' };
      }
      case 'payment':
        if (!approve || !input.payment) throw new Error('protocol');
        return await payment(wallet, accounts[0], input.payment, approve);
      case 'balance': return await wallet.getBalance({ accountId });
      case 'history': {
        const items = [];
        let cursor: string | undefined;
        for (;;) {
          const page = await wallet.getHistory({ accountId, limit: 200, ...(cursor ? { cursor } : {}) });
          items.push(...page.items);
          if (!page.nextCursor) return { items, scan: page.scan, historyComplete: page.historyComplete };
          cursor = page.nextCursor;
        }
      }
      case 'probe': {
        const balance = await wallet.getBalance({ accountId });
        // A new worker generates a fresh scan revision even for identical durable state.
        const { revision: _sessionRevision, ...scan } = balance.scan;
        const operations = (await listPayments(wallet)).map(({ revision: _revision, ...state }) => state);
        // Empty phase-1 wallets must still compare equal to their previous helper's probe.
        return { account: accounts[0], amounts: balance.amounts, scan, ...(operations.length ? { operations } : {}) };
      }
      default: throw new Error('unknown operation');
    }
  } finally { await wallet.close(); }
}

export async function serve(network: BuiltinNetwork | Network, interactive = false) {
  try {
    if (!interactive) {
      const input = JSON.parse(readFileSync(0, 'utf8')) as Request;
      emit('result', await execute(input, network));
      return;
    }
    const lines = createInterface({ input: process.stdin, crlfDelay: Infinity });
    const reader = lines[Symbol.asyncIterator]();
    try {
      const request = await reader.next();
      if (request.done) throw new Error('missing request');
      const input = JSON.parse(request.value) as Request;
      if (input.action !== 'payment') throw new Error('protocol');
      const result = await execute(input, network, async review => {
        emit('review', review);
        const next = await reader.next();
        if (next.done) return { approved: false };
        const reply = JSON.parse(next.value);
        if (reply.operationId !== review.operationId || reply.commitment !== review.commitment ||
            typeof reply.approved !== 'boolean') throw new Error('invalid decision');
        return reply;
      });
      emit('result', result);
    } finally { lines.close(); process.stdin.destroy(); }
  } catch (error) {
    emit('error', isZcashError(error) || error instanceof PaymentError ? error.code : 'WALLET_OPERATION_FAILED');
    process.exitCode = 1;
  }
}
