# Connect a wallet to your node

Once `zovereign health` reports `ready: true`, choose where the wallet runs. For the standalone terminal wallet, follow its [installation and usage guide](https://github.com/zcashlabs/zcash-wallet-cli).

## Wallet on the node host

1. On the host, run `zovereign connect --device local`. Look for `ready: true` and copy the printed `endpoint`. A default installation prints `http://127.0.0.1:9067`. The CLI discovers a custom published port automatically.
2. In your wallet’s **custom server** setting, enter that URL and save. If it asks for separate fields, use the printed host and port with TLS off for this loopback connection. This route requires a wallet that accepts a local plaintext server.
3. Run the wallet’s server test or sync. A successful server test or a wallet scan that catches up to your node confirms the connection.

## Connect a phone wallet

Use a wallet that supports a custom lightwalletd-compatible server over TLS. Vizor offers this setting on [iPhone](https://apps.apple.com/us/app/vizor-private-zcash-wallet/id6776591245) and [Android](https://play.google.com/store/apps/details?id=com.keplr.vizor).

1. **Connect both devices.** Install Tailscale on the node host and the phone, sign both into the same tailnet, and leave Tailscale connected on the phone. On the node host, install Caddy. In the Tailscale admin console, enable MagicDNS and HTTPS certificates. Issuing a certificate makes the node’s DNS name public in certificate transparency logs. [Tailscale downloads](https://tailscale.com/download) · [Caddy installation](https://caddyserver.com/docs/install) · [Tailscale HTTPS setup](https://tailscale.com/docs/how-to/set-up-https-certificates)
2. **On the node host**, run `zovereign connect --device private`, select your phone, and confirm. Check that `allowed_device` names your phone and the host test reports `ready: true` and `tls_verified: true`. Copy the printed `https://…ts.net:8443` endpoint.
3. **On the phone**, enter that endpoint in your wallet’s custom-server settings. In Vizor, open **Settings → Endpoint → Custom endpoint** and enter just the hostname and port, for example `my-node.example-tailnet.ts.net:8443`. Vizor adds HTTPS. Tap **Customise endpoint** and let sync run. If Vizor’s **Use Tor** setting is on, turn it off for this test so Vizor connects directly over Tailscale. This also changes routing for its other requests.
4. **Verify on the phone.** Confirm the wallet syncs and still shows your node as its selected endpoint. The CLI’s `device_verified: false` means the host probe cannot confirm the phone’s connection.

The private endpoint allows one selected phone at a time. To switch phones, run `zovereign connect --remove` on the node host, then repeat step 2. End-to-end sync was verified with Vizor on iPhone. The Android device test is pending.
