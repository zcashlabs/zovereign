# Connect a wallet to your node

Zovereign works with any wallet that can use your own server. Keep wallet spending keys on your personal computer or phone (never on a remote node server) and prefer shielded Unified Addresses. [Learn about Zcash shielded privacy and light wallets](https://z.cash/learn/)

Wallets connect in one of two ways:

- **Light wallets** (phone, desktop and terminal wallets) use the wallet service on port 9067, the standard Zcash light wallet protocol.
- **Wallet servers** (such as [zipherd](https://github.com/atmospherelabs-dev/zipher-server) for exchanges and payment services) also use the node's JSON-RPC. See [Run a wallet server](wallet-server.md).

Once `zovereign health` reports **Ready**, choose where the wallet runs.

## Wallet on the node host

Run `zovereign connect --device local` on the node host.
It tests the wallet service and prints its address, normally `http://127.0.0.1:9067`.
A managed installation finds a custom published port automatically.

Enter the printed address in your wallet's custom server settings.
If the wallet asks for separate fields, enter the host and port, with TLS off for this local loopback connection.
Run the wallet's server test or sync to confirm.

## Wallet on another Mac or Linux computer

Keep the wallet keys on the wallet computer.
On the node host, run `zovereign --json connect` and note the published wallet port (`HostPort` under `bindings`, normally `9067`).
On the wallet computer, open an SSH tunnel to that port and leave it running:

```sh
ssh -N -L 9067:127.0.0.1:9067 USER@NODE_HOST
```

Then enter `http://127.0.0.1:9067` in the wallet's custom server settings, with TLS off.
If the Zovereign CLI is installed on the wallet computer, `zovereign connect --test http://127.0.0.1:9067` tests the tunnel without Docker.

## Connect a phone wallet

Use a wallet that supports a custom Zcash light wallet server over TLS. Vizor offers this setting on [iPhone](https://apps.apple.com/us/app/vizor-private-zcash-wallet/id6776591245) and [Android](https://play.google.com/store/apps/details?id=com.keplr.vizor).

1. **Connect both devices.** Install Tailscale on the node host and the phone, sign both into the same tailnet, and leave Tailscale connected on the phone. On the node host, install Caddy. On Linux servers that install Caddy via `apt`, stop and disable the default system service (`sudo systemctl disable --now caddy`) so Zovereign's dedicated per-profile Caddy owns port `8443`. If the Linux host runs a firewall such as UFW, allow port `8443/tcp` on the `tailscale0` interface only (`sudo ufw allow in on tailscale0 to any port 8443 proto tcp`) — never on your public interface. In the Tailscale admin console, enable MagicDNS and HTTPS certificates. Issuing a certificate makes the node’s DNS name public in certificate transparency logs. [Tailscale downloads](https://tailscale.com/download) · [Caddy installation](https://caddyserver.com/docs/install) · [Tailscale HTTPS setup](https://tailscale.com/docs/how-to/set-up-https-certificates)
2. **On the node host**, run `zovereign connect --device private`, select your phone, and confirm. Check that the allowed device names your phone and the host verified a compact block over trusted TLS. Copy the printed `https://…ts.net:8443` endpoint.
3. **On the phone**, enter that endpoint in your wallet’s custom-server settings. In Vizor, open **Settings → Endpoint → Custom endpoint** and enter just the hostname and port, for example `my-node.example-tailnet.ts.net:8443`. Vizor adds HTTPS. Tap **Customise endpoint** and let sync run. If Vizor’s **Use Tor** setting is on, turn it off for this test so Vizor connects directly over Tailscale. This also changes routing for its other requests.
4. **Verify on the phone.** Confirm the wallet syncs and still shows your node as its selected endpoint. The CLI’s `device_verified: false` means the host probe cannot confirm the phone’s connection.

The private endpoint allows one selected phone at a time. To switch phones, run `zovereign connect --remove` on the node host, then repeat step 2. End-to-end sync was verified with Vizor on iPhone. The Android device test is pending.
