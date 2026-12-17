//! Wallet server mode: Zakura's JSON-RPC for wallet servers such as zipherd.
//!
//! Off by default. When enabled, the runtime requires Zakura's cookie on every
//! RPC call, publishes the RPC on the Docker host's loopback only, and keeps a
//! copy of the cookie in a dedicated volume readable by one group. The three
//! settings live on the container, so `update` and `rollback` preserve them.
use super::{compatibility, environment, s, text, Manager, Network};
use crate::{error::bail, Result};
use anyhow::Context;
use serde_json::{json, Value};

/// Runtime switch read by `stack.py`.
pub const ENV: &str = "ZOVEREIGN_WALLET_RPC";
/// Group allowed to read the published cookie.
pub const GROUP_ENV: &str = "ZOVEREIGN_WALLET_RPC_GROUP";
/// Where the cookie volume is mounted in the runtime container.
pub const MOUNT: &str = "/wallet-rpc";
/// The zipherd image's user and group.
pub const DEFAULT_GROUP: u32 = 65532;
const RPC_PORT: &str = "8232/tcp";

/// The host port wallet servers expect for each network.
#[must_use]
pub fn default_port(network: Network) -> u16 {
    match network {
        Network::Mainnet => 8232,
        Network::Testnet => 18232,
    }
}

/// The cookie volume of a managed container.
#[must_use]
pub fn volume_name(container: &str) -> String {
    format!("{container}-wallet-rpc")
}

/// Wallet server settings as the container records them.
pub(crate) fn state(i: &Value) -> Value {
    let env = environment(i);
    let flag = env.get(ENV).is_some_and(|v| v == "1");
    let binding = i["HostConfig"]["PortBindings"][RPC_PORT]
        .as_array()
        .and_then(|b| b.first())
        .map(|b| {
            (
                b["HostIp"].as_str().unwrap_or("").to_owned(),
                b["HostPort"].as_str().unwrap_or("").to_owned(),
            )
        });
    let mount = i["Mounts"].as_array().and_then(|mounts| {
        mounts
            .iter()
            .find(|m| m["Destination"] == MOUNT)
            .and_then(|m| m["Name"].as_str().map(str::to_owned))
    });
    let tls = env.get("TLS_CERT").is_some_and(|v| !v.is_empty());
    let grpc = i["HostConfig"]["PortBindings"]["9067/tcp"]
        .as_array()
        .and_then(|b| b.first())
        .map(|b| {
            format!(
                "{}://{}:{}",
                if tls { "https" } else { "http" },
                host(b["HostIp"].as_str().unwrap_or("127.0.0.1")),
                b["HostPort"].as_str().unwrap_or("9067")
            )
        });
    let enabled = flag && binding.is_some() && mount.is_some();
    let partial = !enabled && (flag || binding.is_some() || mount.is_some());
    json!({
        "enabled": enabled,
        "incomplete": partial,
        "node_rpc": binding.map(|(ip, port)| format!("http://{}:{port}", host(&ip))),
        "cookie_volume": mount,
        "cookie_file": ".cookie",
        "group": env.get(GROUP_ENV).and_then(|g| g.parse::<u32>().ok()).unwrap_or(DEFAULT_GROUP),
        "compact_blocks": grpc,
        "compact_blocks_tls": tls,
    })
}

/// Why an older runtime image cannot turn on wallet server mode.
pub(crate) const OLD_IMAGE: &str = "This runtime image predates wallet server mode. Update the runtime first with 'zovereign update'";

/// Recreating the container drops a volume subpath, so it would open the wrong
/// data. `update` refuses the same layouts.
fn refuse_subpath(i: &Value) -> Result<()> {
    if i["HostConfig"]["Mounts"]
        .as_array()
        .into_iter()
        .flatten()
        .any(|m| {
            m["VolumeOptions"]["Subpath"]
                .as_str()
                .is_some_and(|p| !p.is_empty())
        })
    {
        bail!("This container uses a volume subpath, which recreating it cannot preserve. Use the reviewed copy migration first");
    }
    Ok(())
}

fn host(ip: &str) -> String {
    if ip.contains(':') {
        format!("[{ip}]")
    } else if ip.is_empty() {
        "127.0.0.1".into()
    } else {
        ip.into()
    }
}

/// The container layout with wallet server mode on, as `replace` recreates it.
pub(crate) fn enabled_layout(i: &Value, port: u16, group: u32, volume: &str) -> Result<Value> {
    let mut layout = disabled_layout(i)?;
    let env = layout["Config"]["Env"]
        .as_array_mut()
        .context("Container has no environment")?;
    env.push(json!(format!("{ENV}=1")));
    env.push(json!(format!("{GROUP_ENV}={group}")));
    layout["HostConfig"]["PortBindings"][RPC_PORT] =
        json!([{"HostIp": "127.0.0.1", "HostPort": port.to_string()}]);
    layout["Mounts"]
        .as_array_mut()
        .context("Container has no mounts")?
        .push(json!({"Type": "volume", "Name": volume, "Destination": MOUNT, "RW": true}));
    Ok(layout)
}

/// The container layout with every wallet server setting removed.
pub(crate) fn disabled_layout(i: &Value) -> Result<Value> {
    let mut layout = i.clone();
    layout["Config"]["Env"]
        .as_array_mut()
        .context("Container has no environment")?
        .retain(|e| {
            e.as_str().is_none_or(|e| {
                !e.starts_with(&format!("{ENV}=")) && !e.starts_with(&format!("{GROUP_ENV}="))
            })
        });
    if let Some(ports) = layout["HostConfig"]["PortBindings"].as_object_mut() {
        ports.remove(RPC_PORT);
    }
    layout["Mounts"]
        .as_array_mut()
        .context("Container has no mounts")?
        .retain(|m| m["Destination"] != MOUNT);
    Ok(layout)
}

impl Manager {
    /// Report the wallet server settings without changing anything.
    ///
    /// # Errors
    /// Returns an error if the managed installation cannot be verified.
    pub fn wallet_server(&self) -> Result<Value> {
        let c = self.config()?;
        let i = self.installation(&c)?;
        let mut report = state(&i);
        report["network"] = json!(self.network());
        report["running"] = json!(i["State"]["Running"] == true);
        Ok(report)
    }

    /// Turn on wallet server mode by recreating the container with the same image.
    ///
    /// The change is journaled like an update: the previous container is retained
    /// until `update --accept`, and `update --rollback` restores it.
    ///
    /// # Errors
    /// Refuses a pending update, a stopped node, a node without address history,
    /// an occupied local port, or settings that cannot be preserved.
    pub fn enable_wallet_server(&self, port: u16, group: u32) -> Result<Value> {
        let _lock = self.store.lock()?;
        let c = self.config()?;
        let i = self.installation(&c)?;
        if state(&i)["enabled"] == true {
            return self.wallet_server();
        }
        if c.pending.is_some() || c.previous.is_some() {
            bail!("Resolve the previous update first: rollback, or 'update --accept' after verifying health");
        }
        if port == 0 {
            bail!("Use a nonzero port");
        }
        if i["State"]["Running"] != true {
            bail!("Start the node first: wallet server mode checks its address history");
        }
        refuse_subpath(&i)?;
        let history = self.address_history_in(&c.container)?;
        if history["unsupported"] == true {
            bail!("{OLD_IMAGE}");
        }
        if self.health()?["ready"] != true {
            bail!("Wait until 'zovereign health' reports Ready: turning on wallet server mode restarts the node");
        }
        if history["ok"] != true {
            let reason = history["error"].as_str().unwrap_or("unknown error");
            if history["pending"] == true {
                bail!("The node RPC is not answering yet ({reason}). Wait for 'zovereign status' to show the node, then rerun");
            }
            bail!("This node cannot serve transparent address history ({reason}), which wallet servers need");
        }
        self.check_local_port(&c.context, port)?;
        let volume = volume_name(&c.container);
        self.docker.run(&s(&["volume", "create", &volume]))?;
        let layout = enabled_layout(&i, port, group, &volume)?;
        self.reconfigure(c, &layout)?;
        let mut report = self.wallet_server()?;
        report["changed"] = json!(true);
        report["address_history"] = history;
        report["next"] = json!("Run 'zovereign health'. When it is ready, keep the change with 'zovereign update --accept', or undo it with 'zovereign update --rollback'.");
        Ok(report)
    }

    /// Turn off wallet server mode. The cookie volume is kept.
    ///
    /// # Errors
    /// Refuses a pending update or settings that cannot be preserved.
    pub fn disable_wallet_server(&self) -> Result<Value> {
        let _lock = self.store.lock()?;
        let c = self.config()?;
        let i = self.installation(&c)?;
        let current = state(&i);
        if current["enabled"] != true && current["incomplete"] != true {
            return self.wallet_server();
        }
        if c.pending.is_some() || c.previous.is_some() {
            bail!("Resolve the previous update first: rollback, or 'update --accept' after verifying health");
        }
        refuse_subpath(&i)?;
        let layout = disabled_layout(&i)?;
        self.reconfigure(c, &layout)?;
        let mut report = self.wallet_server()?;
        report["changed"] = json!(true);
        report["cookie_volume_kept"] = current["cookie_volume"].clone();
        report["next"] = json!("Run 'zovereign health'. When it is ready, keep the change with 'zovereign update --accept', or undo it with 'zovereign update --rollback'.");
        Ok(report)
    }

    /// Recreate the container from `layout` with its current image, journaled like an update.
    fn reconfigure(&self, c: crate::Config, layout: &Value) -> Result<Value> {
        let image = self
            .docker
            .inspect("image", text(&layout["Image"])?.as_str())?
            .context("Current image missing")?;
        let contract = compatibility(&image)?;
        self.replace(c, layout, &image, &image, contract, None)
    }

    /// Catch an occupied loopback port before the node is stopped. Only a local
    /// Docker engine shares this computer's ports.
    fn check_local_port(&self, context: &str, port: u16) -> Result<()> {
        let contexts = self.docker.json(&s(&["context", "inspect", context]))?;
        let local = contexts[0]["Endpoints"]["docker"]["Host"]
            .as_str()
            .is_some_and(|h| h.starts_with("unix://"));
        if local && std::net::TcpListener::bind(("127.0.0.1", port)).is_err() {
            bail!("Port {port} is already in use on this computer. Choose another with --port");
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn container() -> Value {
        json!({
            "Image": "sha256:image",
            "Config": {"Env": ["DATA_DIR=/data", "TLS_CERT="]},
            "HostConfig": {"PortBindings": {"9067/tcp": [{"HostIp": "127.0.0.1", "HostPort": "9067"}]}},
            "Mounts": [{"Type": "volume", "Name": "zovereign-data", "Destination": "/data", "RW": true}],
        })
    }

    #[test]
    fn enabling_adds_loopback_rpc_cookie_volume_and_switch_only() {
        let off = container();
        assert_eq!(state(&off)["enabled"], false);
        assert_eq!(state(&off)["incomplete"], false);
        let on = enabled_layout(&off, 8232, 1000, "zovereign-wallet-rpc").unwrap();
        let report = state(&on);
        assert_eq!(report["enabled"], true);
        assert_eq!(report["node_rpc"], "http://127.0.0.1:8232");
        assert_eq!(report["cookie_volume"], "zovereign-wallet-rpc");
        assert_eq!(report["group"], 1000);
        assert_eq!(report["compact_blocks"], "http://127.0.0.1:9067");
        assert_eq!(
            on["HostConfig"]["PortBindings"]["8232/tcp"],
            json!([{"HostIp": "127.0.0.1", "HostPort": "8232"}])
        );
        assert_eq!(on["Mounts"].as_array().unwrap().len(), 2);
        assert_eq!(disabled_layout(&on).unwrap(), off);
    }

    #[test]
    fn enabling_twice_does_not_duplicate_settings() {
        let on = enabled_layout(&container(), 8232, DEFAULT_GROUP, "v").unwrap();
        let again = enabled_layout(&on, 18232, DEFAULT_GROUP, "v").unwrap();
        assert_eq!(again["Config"]["Env"].as_array().unwrap().len(), 4);
        assert_eq!(again["Mounts"].as_array().unwrap().len(), 2);
        assert_eq!(state(&again)["node_rpc"], "http://127.0.0.1:18232");
    }

    #[test]
    fn a_partial_configuration_is_reported_not_trusted() {
        let mut i = container();
        i["Config"]["Env"]
            .as_array_mut()
            .unwrap()
            .push(json!(format!("{ENV}=1")));
        let report = state(&i);
        assert_eq!(report["enabled"], false);
        assert_eq!(report["incomplete"], true);
    }

    #[test]
    fn tls_installations_report_https_compact_blocks() {
        let mut i = container();
        i["Config"]["Env"] = json!(["TLS_CERT=/tls/cert.pem"]);
        assert_eq!(state(&i)["compact_blocks"], "https://127.0.0.1:9067");
        assert_eq!(state(&i)["compact_blocks_tls"], true);
    }

    #[test]
    fn default_ports_follow_the_network() {
        assert_eq!(default_port(Network::Mainnet), 8232);
        assert_eq!(default_port(Network::Testnet), 18232);
        assert_eq!(volume_name("zovereign"), "zovereign-wallet-rpc");
    }
}
