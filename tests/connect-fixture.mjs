// Minimal loopback HTTP/2 gRPC server for the two compact-block reads used by connect.
import { createServer, createSecureServer } from 'node:http2';
import { readFileSync } from 'node:fs';

const [mode, cert, key] = process.argv.slice(2);
const server = cert ? createSecureServer({cert:readFileSync(cert), key:readFileSync(key)}) : createServer();
server.on('stream', (stream, headers) => {
  const parts = [];
  stream.on('data', part => parts.push(part));
  stream.on('end', () => {
    const path = headers[':path'];
    let body;
    if (path === '/cash.z.wallet.sdk.rpc.CompactTxStreamer/GetLightdInfo') {
      const chain = Buffer.from(mode === 'wrong-chain' ? 'test' : 'main');
      body = Buffer.from([34, chain.length, ...chain, 56, 80, 96, mode === 'lagging' ? 120 : 81]);
    } else if (path === '/cash.z.wallet.sdk.rpc.CompactTxStreamer/GetBlock' &&
        Buffer.concat(parts).equals(Buffer.from([0,0,0,0,2,8,79]))) {
      body = Buffer.from([16, mode === 'wrong-block' ? 78 : 79, 26, 32, ...Buffer.alloc(32, 1)]);
    } else { stream.respond({':status':404}); stream.end(); return; }
    const prefix = Buffer.alloc(5);
    prefix.writeUInt32BE(body.length,1);
    const limits = {};
    if (path.endsWith('/GetLightdInfo') && (mode === 'with-limits' || mode === 'invalid-limits')) {
      limits['x-zovereign-max-active-rpcs'] = '32';
      limits['x-zovereign-max-block-scans'] = mode === 'invalid-limits' ? '32' : '4';
    }
    stream.respond({':status':200, 'content-type':'application/grpc', ...limits}, {waitForTrailers:true});
    stream.on('wantTrailers', () => stream.sendTrailers({'grpc-status':'0'}));
    stream.end(Buffer.concat([prefix, body]));
  });
});
server.listen(0,'127.0.0.1', () => console.log(server.address().port));
