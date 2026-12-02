import { createHash } from 'node:crypto';
import { readFileSync, writeFileSync } from 'node:fs';

// Port the two preset additions from zcashlabs/zcashjs PR 41 to the pinned npm build.
// Refuse any unexpected input when changing the SDK pin.
const preset = new URL('./node_modules/@zcashlabs/zcash.js/dist/src/network-presets.js', import.meta.url);
const original = readFileSync(preset);
if (createHash('sha256').update(original).digest('hex') !== 'a34db2d72074750a236bf90f15789ec7192a51568cc87425c38c86fd47e19d0a') {
  throw Error('Unexpected network preset in SDK distribution');
}
writeFileSync(preset, original.toString().replace('zcash-js-network/1', 'zcash-js-network/2')
  .replace('Nu6_3: 3428143,', 'Nu6_3: 3428143,\n                Nu7: 3543405,')
  .replace('Nu6_3: 4134000,', 'Nu6_3: 4134000,\n                Nu7: 4465026,'));
const { defineNetwork, getConsensusContext } = await import('@zcashlabs/zcash.js');
for (const [name, height] of [['mainnet', 3543405], ['testnet', 4465026]]) {
  const network = await defineNetwork(name);
  if (getConsensusContext({ network, targetHeight: height }).branchId !== 0x77190ad9 ||
      getConsensusContext({ network, targetHeight: height - 1 }).branchId === 0x77190ad9) {
    throw Error('Unexpected NU7 activation in native codec');
  }
}
