//! Transparent address history: whether the node's address index answers
//! `getaddresstxids`, `getaddressbalance` and `getaddressutxos` with what its
//! own blocks show. Wallet servers such as zipherd need these methods to show
//! complete transparent balances.
use super::{s, Manager};
use crate::Result;
use serde_json::{json, Value};

/// Why an older runtime image reports no address history.
pub(crate) const OLD_IMAGE: &str =
    "This runtime image predates the address history check. Update the runtime with 'zovereign update'";

impl Manager {
    /// Check that the running node serves transparent address history.
    ///
    /// # Errors
    /// Returns an error if the installation cannot be verified or Docker cannot run the check.
    pub fn address_history(&self) -> Result<Value> {
        let c = self.config()?;
        let i = self.installation(&c)?;
        if i["State"]["Running"] != true {
            return Ok(json!({"ok": false, "pending": true, "error": "The node is stopped"}));
        }
        self.address_history_in(&c.container)
    }

    /// Run the check in `container`. The reply has `ok`, and when the check
    /// cannot run yet `pending`, or on an older image `unsupported`.
    pub(crate) fn address_history_in(&self, container: &str) -> Result<Value> {
        let out = self.docker.output(&s(&[
            "exec",
            container,
            "python3",
            "/opt/zovereign/stack.py",
            "address-history",
        ]))?;
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        Ok(serde_json::from_str(stdout.trim()).unwrap_or_else(|_| {
            // Older images only know run, health and status.
            if stderr.contains("usage: stack.py") {
                json!({"ok": false, "unsupported": true, "error": OLD_IMAGE})
            } else {
                json!({"ok": false, "error": stderr.trim()})
            }
        }))
    }
}
