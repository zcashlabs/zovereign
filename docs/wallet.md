# Connect a wallet to your node

Once `zovereign health` reports `ready: true`, choose where the wallet runs. For the standalone terminal wallet, follow its [installation and usage guide](https://github.com/zcashlabs/zcash-wallet-cli).

## Wallet on the node host

Run `zovereign connect --device local` on the node host. It probes Ztreamer and prints the wallet endpoint, normally `http://127.0.0.1:9067`. A managed installation discovers a custom published port automatically.

- **Standalone terminal wallet:** Install the CLI and its helper on the computer holding your keys. Probe the printed address using `zcash-wallet-cli probe URL`. For a new wallet, use `zcash-wallet-cli init --endpoint URL` and then `zcash-wallet-cli sync`. Substitute the printed endpoint for `URL`. [Wallet installation and first use](https://github.com/zcashlabs/zcash-wallet-cli)
- **Other wallet app:** Enter the printed endpoint in the app’s custom server settings. If it asks for separate fields, enter the host and port with TLS off for this local loopback connection. Run the app’s server test or sync to confirm.

## Wallet on another Mac or Linux computer

Keep the wallet keys on the wallet computer. Use `zovereign --json connect` on the node host to find its published wallet port. Follow the SSH steps on the wallet computer, then run `zcash-wallet-cli probe` with the local end of the tunnel. [SSH setup and first sync](https://github.com/zcashlabs/zcash-wallet-cli/blob/main/docs/wallet.md#connect-to-a-node-on-another-computer)

## Connect a phone wallet

Use a wallet that supports a custom Zcash lightwallet gRPC server over TLS. Vizor offers this setting on [iPhone](https://apps.apple.com/us/app/vizor-private-zcash-wallet/id6776591245) and [Android](https://play.google.com/store/apps/details?id=com.keplr.vizor).

1. **Connect both devices.** Install Tailscale on the node host and the phone, sign both into the same tailnet, and leave Tailscale connected on the phone. On the node host, install Caddy. In the Tailscale admin console, enable MagicDNS and HTTPS certificates. Issuing a certificate makes the node’s DNS name public in certificate transparency logs. [Tailscale downloads](https://tailscale.com/download) · [Caddy installation](https://caddyserver.com/docs/install) · [Tailscale HTTPS setup](https://tailscale.com/docs/how-to/set-up-https-certificates)
2. **On the node host**, run `zovereign connect --device private`, select your phone, and confirm. Check that `allowed_device` names your phone and the host test reports `ready: true` and `tls_verified: true`. Copy the printed `https://…ts.net:8443` endpoint.
3. **On the phone**, enter that endpoint in your wallet’s custom-server settings. In Vizor, open **Settings → Endpoint → Custom endpoint** and enter just the hostname and port, for example `my-node.example-tailnet.ts.net:8443`. Vizor adds HTTPS. Tap **Customise endpoint** and let sync run. If Vizor’s **Use Tor** setting is on, turn it off for this test so Vizor connects directly over Tailscale. This also changes routing for its other requests.
4. **Verify on the phone.** Confirm the wallet syncs and still shows your node as its selected endpoint. The CLI’s `device_verified: false` means the host probe cannot confirm the phone’s connection.

The private endpoint allows one selected phone at a time. To switch phones, run `zovereign connect --remove` on the node host, then repeat step 2. End-to-end sync was verified with Vizor on iPhone. The Android device test is pending.
