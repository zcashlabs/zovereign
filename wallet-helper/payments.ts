import { randomUUID } from 'node:crypto';
import { formatZec, parseZec } from '@zcashlabs/zcash.js';
import type { AccountRecord, MemoInput, PaymentState, Proposal, TransactionPolicy, WalletClient } from '@zcashlabs/zcash.js';

export type PaymentAction =
  | { kind: 'send'; recipient: string; amount?: string; memo?: string; requestId?: string }
  | { kind: 'shield'; requestId?: string }
  | { kind: 'resume'; operationId?: string; mode: 'inspect' | 'retry' | 'abandon' };

export type Review = { operationId: string; commitment: string; action: string } & Record<string, unknown>;
export type Decision = { approved: boolean; secret?: string };
export type Approve = (review: Review) => Promise<Decision>;

export const shieldPolicy: TransactionPolicy = {
  spendPools: ['transparent', 'ironwood'], transparent: 'allow-owned', changePool: 'ironwood',
  feeRule: 'zip317-standard', confirmations: { trusted: 3, untrusted: 3, allowZeroConfirmationShielding: false },
  expiry: { kind: 'offset', blocks: 80 }, lockExpiryBlocks: 20, shieldingThreshold: parseZec('0.0001'),
  freshness: { mode: 'require-synced', maxLagBlocks: 0 },
};

// Only fixed diagnostic codes cross the Rust boundary. Never interpolate a memo, phrase or address.
export class PaymentError extends Error {
  constructor(readonly code: string) { super(code); }
}

function invalid(): never { throw new PaymentError('INVALID_PAYMENT_REQUEST'); }

function parseSend(action: Extract<PaymentAction, { kind: 'send' }>) {
  let { recipient, amount } = action;
  let memo: MemoInput | undefined = action.memo === undefined ? undefined : { text: action.memo };
  if (recipient.startsWith('zcash:')) {
    if (amount !== undefined || memo !== undefined) invalid();
    // Single-recipient ZIP 321 subset. Never silently drop indexed recipients or required fields.
    const uri = /^zcash:([a-zA-Z0-9]+)\?([^#\s]+)$/.exec(recipient);
    if (!uri) invalid();
    recipient = uri[1];
    const seen = new Set<string>();
    for (const field of uri[2].split('&')) {
      const [key, value, ...more] = field.split('=');
      if (more.length || seen.has(key) || !value) invalid();
      seen.add(key);
      if (key === 'amount') amount = value;
      else if (key === 'memo') {
        const bytes = Buffer.from(value, 'base64url');
        if (bytes.length > 512 || bytes.toString('base64url') !== value) invalid();
        memo = { bytes };
      } else invalid();
    }
  }
  if (!amount || !/^(0|[1-9][0-9]*)(\.[0-9]{1,8})?$/.test(amount)) invalid();
  const value = parseZec(amount);
  if (value <= 0n || (memo?.text !== undefined && Buffer.byteLength(memo.text) > 512)) invalid();
  return { to: recipient, amount: value, ...(memo ? { memo } : {}) };
}

function displayMemo(memo: MemoInput) {
  if (memo.text !== undefined) return { text: memo.text };
  const data = Buffer.from(memo.bytes);
  try {
    const text = new TextDecoder('utf-8', { fatal: true }).decode(data).replace(/\0+$/, '');
    return { text };
  } catch { return { hex: data.toString('hex') }; }
}

function showProposal(action: 'send' | 'shield', proposal: Proposal): Review {
  return {
    action, operationId: proposal.operationId, commitment: proposal.reviewCommitment,
    totalFeeZEC: formatZec(proposal.totalFee), lockExpiryHeight: proposal.lockExpiryHeight,
    steps: proposal.steps.map(step => ({
      step: step.index, dependsOn: step.dependsOn, expiryHeight: step.expiryHeight, feeZEC: formatZec(step.fee),
      inputs: step.inputs.map(input => ({ pool: input.pool, amountZEC: formatZec(input.value) })),
      outputs: step.outputs.map(output => ({
        kind: output.kind, receiverPool: output.pool, recipient: output.address ?? 'wallet internal',
        amountZEC: formatZec(output.amount),
        ...(output.memo ? { memo: displayMemo(output.memo) } : {}),
      })),
    })),
    privacy: action === 'shield' ? 'Transparent inputs and the amount entering the shielded pool are publicly visible.'
      : proposal.steps.some(step => step.outputs.some(out => out.pool === 'transparent'))
        ? 'The transparent recipient and amount are publicly visible.' : 'The recipient and amount are shielded on chain.',
  };
}

export async function listPayments(wallet: WalletClient): Promise<PaymentState[]> {
  const all = [];
  let cursor: string | undefined;
  do {
    const page = await wallet.operations.list({ limit: 200, ...(cursor ? { cursor } : {}) });
    all.push(...page.items);
    cursor = page.nextCursor ?? undefined;
  } while (cursor);
  return all;
}

async function resume(wallet: WalletClient, action: Extract<PaymentAction, {kind: 'resume'}>, approve: Approve) {
  if (!['inspect', 'retry', 'abandon'].includes(action.mode)) invalid();
  if (!action.operationId) {
    if (action.mode !== 'inspect') invalid();
    return { operations: await listPayments(wallet) };
  }
  let operationId = action.operationId;
  if (/^[0-9a-f]{64}$/i.test(operationId)) {
    const txid = operationId.toLowerCase();
    const matches = (await listPayments(wallet)).filter(s => s.operationId === operationId ||
      s.steps.some(step => step.txid === txid));
    if (matches.length !== 1) throw new PaymentError('TRANSACTION_NOT_UNIQUELY_IDENTIFIED');
    operationId = matches[0].operationId;
  }
  const pending = await wallet.operations.resume({ operationId });
  let state = await pending.snapshot();
  if (state.steps.some(s => s.txid) && state.phase !== 'abandoned') {
    // An observation can update a reorged receipt. A failed observation never enables a retry.
    const observed = pending.events({ signal: AbortSignal.timeout(20_000) })[Symbol.asyncIterator]();
    try {
      const next = await observed.next();
      if (next.done) throw new PaymentError('OBSERVATION_UNAVAILABLE');
      state = next.value;
    } catch {
      if (action.mode === 'inspect') return { observation: 'unavailable', payment: state };
      throw new PaymentError('OBSERVATION_UNAVAILABLE');
    } finally { await observed.return?.(); }
  }
  if (action.mode === 'inspect') return { payment: state };
  if (action.mode === 'retry') {
    const retryable = (s: PaymentState['steps'][number]) => s.observation?.state === 'notSeen' || s.observation?.state === 'offMainChain';
    if (!state.steps.length || state.phase === 'abandoned' || !state.steps.every(s => s.txid && s.exactBytesSha256)
        || !state.steps.some(s => retryable(s) && !s.expiry.reached && !s.blockedBy.length)) {
      throw new PaymentError('NO_RETRYABLE_RETAINED_TRANSACTION');
    }
  } else if (state.phase !== 'proposed' || state.steps.some(s => s.txid)) {
    throw new PaymentError('ONLY_UNBUILT_PROPOSALS_CAN_BE_ABANDONED');
  }
  const review = { action: action.mode, operationId: state.operationId, commitment: state.revision, payment: state };
  if (!(await approve(review)).approved) return { cancelled: true, payment: state };
  return { payment: action.mode === 'retry' ? await pending.broadcast() :
    await wallet.operations.abandon({ operationId: state.operationId }) };
}

export async function payment(wallet: WalletClient, account: AccountRecord, action: PaymentAction, approve: Approve) {
  if (action.kind === 'resume') return resume(wallet, action, approve);
  if (account.viewOnly || account.accountIndex === null) throw new PaymentError('WATCH_ONLY_ACCOUNT');
  const history = await listPayments(wallet);
  // The SDK may keep an entry in 'observing' after every step has a mined observation.
  const unfinished = history.find(state => state.phase !== 'complete' && state.phase !== 'abandoned'
    && !(state.steps.length && state.steps.every(step => step.txid && step.observation?.state === 'mined')));
  if (unfinished) throw new PaymentError('UNRESOLVED_OPERATION_USE_RESUME');
  const idempotencyKey = action.requestId ?? randomUUID();
  if (!/^[A-Za-z0-9_-]{1,128}$/.test(idempotencyKey)) invalid();
  const intent = action.kind === 'send' ? parseSend(action) : { kind: 'shield' as const, toPool: 'ironwood' as const };
  const status = await wallet.sync();
  if (!status.targetReached) throw new PaymentError('SYNC_REQUIRED');
  const proposal = await wallet.propose({ ...intent, accountId: account.id, idempotencyKey });
  if (history.some(s => s.operationId === proposal.operationId)) throw new PaymentError('EXISTING_OPERATION_USE_RESUME');
  let decision: Decision;
  try { decision = await approve(showProposal(action.kind, proposal)); }
  catch (error) {
    await wallet.operations.abandon({ operationId: proposal.operationId });
    throw error;
  }
  if (!decision.approved) {
    return { cancelled: true, payment: await wallet.operations.abandon({ operationId: proposal.operationId }) };
  }
  if (!decision.secret) throw new PaymentError('SIGNER_REQUIRED');
  const mnemonic = Buffer.from(decision.secret, 'utf8');
  delete decision.secret;
  const signer = await wallet.accounts.restoreSigner({ accountId: account.id, mnemonic }).finally(() => mnemonic.fill(0));
  try {
    // send({proposal}) is the SDK executor for both reviewed send and shielding proposals.
    const pending = await wallet.send({ proposal, signer });
    return { payment: await pending.snapshot() };
  } finally { await signer.dispose(); }
}
