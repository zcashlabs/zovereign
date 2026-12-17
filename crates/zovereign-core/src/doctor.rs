//! Read-only observations used by the CLI checklist and the existing JSON report.
use crate::Config;
use serde_json::{json, Value};

/// Minimum operating headroom for an existing data volume, separate from fresh setup.
pub const LOW_DISK_BYTES: u64 = 20 * 1024_u64.pow(3);

/// Which database the recent log evidence identifies.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Corruption {
    /// An LMDB error or an explicit Ztreamer index corruption message.
    WalletIndex,
    /// A corruption message that cannot be attributed to the wallet index.
    Unidentified,
}

pub(crate) fn corruption(stdout: &[u8], stderr: &[u8]) -> Option<Corruption> {
    let mut result = None;
    for stream in [stdout, stderr] {
        for line in String::from_utf8_lossy(stream).lines() {
            let line = line.to_ascii_lowercase();
            if line.contains("mdb_corrupted")
                || line.contains("mdb_page_notfound")
                || ((line.contains("ztreamer-index") || line.contains("ztreamerd"))
                    && line.contains("corruption"))
            {
                return Some(Corruption::WalletIndex);
            }
            if line.contains("corruption") {
                result = Some(Corruption::Unidentified);
            }
        }
    }
    result
}

/// Observations collected from the managed container. Missing measurements were not obtained.
#[derive(Debug)]
pub struct ContainerChecks {
    /// Whether Docker reports a running container.
    pub running: bool,
    /// Whether Docker reports that the last exit was caused by memory exhaustion.
    pub oom_killed: bool,
    /// Explicit container RAM cap in bytes, when configured.
    pub memory_limit: Option<u64>,
    /// Error reported by Docker for this container, if any.
    pub error: Option<String>,
    /// Docker healthcheck state, when available.
    pub health: Option<String>,
    /// Free bytes observed inside the mounted data volume, when running.
    pub free_bytes: Option<u64>,
    /// Evidence in the last 200 lines of the container logs.
    pub corruption: Option<Corruption>,
    /// Transparent address history check, when running (`ok`, `pending`, `error`).
    pub address_history: Option<Value>,
    /// Wallet server mode settings recorded on the container.
    pub wallet_server: Value,
}

/// Installation and container observations from a single diagnostic pass.
#[derive(Debug)]
pub struct Diagnosis {
    /// Configuration against which the engine and volume identity were checked.
    pub config: Config,
    /// Absent when the managed container does not exist.
    pub container: Option<ContainerChecks>,
    /// Consensus observations and release support window.
    pub readiness: Value,
}

impl Diagnosis {
    /// Render the existing machine-readable findings and update-journal fields.
    pub fn summary(&self) -> Value {
        let mut findings = Vec::new();
        if let Some(action) = self.readiness["action"].as_str() {
            findings.push(action);
        }
        if self.config.pending.is_some() {
            findings.push("Interrupted update: use repair --action rollback to restore the retained container");
        }
        if let Some(c) = &self.container {
            if c.oom_killed {
                findings.push("Out of memory: increase Docker/VM memory");
            }
            if let Some(detail) = &c.error {
                findings.push(detail);
            }
            if c.running && c.health.as_deref() == Some("unhealthy") {
                findings.push(
                    "Health checks failed: inspect logs and runtime progress before restarting",
                );
            }
            if c.free_bytes.is_some_and(|free| free < LOW_DISK_BYTES) {
                findings.push("Less than 20 GiB free: expand the data disk");
            }
            if c.address_history.as_ref().is_some_and(|h| {
                h["ok"] == false && h["pending"] != true && h["unsupported"] != true
            }) {
                findings.push(
                    "The node cannot serve transparent address history, which wallet servers need",
                );
            }
            if c.wallet_server["incomplete"] == true {
                findings.push("Wallet server mode is partly configured; rerun 'connect --device server' or 'connect --device server --remove'");
            }
            match c.corruption {
                Some(Corruption::WalletIndex) => findings.push("ztreamer reported an index corruption error; inspect container logs before rebuilding /data/ztreamer-index"),
                Some(Corruption::Unidentified) => findings.push("Recent logs contain a corruption error; identify the affected database before repairing it"),
                None => (),
            }
        } else {
            findings.push("Managed container is missing; retained update container may be recoverable with repair --action rollback");
        }
        json!({"readiness":self.readiness,"findings":findings,"pending":self.config.pending,"previous":self.config.previous,"data_preserved":true})
    }
}
