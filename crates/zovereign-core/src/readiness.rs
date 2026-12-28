//! Release lifetimes are independent of consensus activation schedules.
use crate::{config::atomic_json, manager::environment, Manager};
use serde_json::{json, Value};

// Zakura warns three days before its cutoff at the post-NU7 25-second spacing.
const WARNING_BLOCKS: u64 = 3 * 86_400 / 25;

fn support(limit: Option<u64>, height: Option<u64>) -> &'static str {
    match (limit, height) {
        (Some(last), Some(h)) if h > last => "exceeded",
        (Some(last), Some(h)) if h == last => "reached",
        (Some(last), Some(h)) if last - h <= WARNING_BLOCKS => "approaching",
        (Some(_), Some(_)) => "supported",
        _ => "unknown",
    }
}

impl Manager {
    pub(crate) fn readiness(&self, container: &Value, runtime: &Value) -> Value {
        let env = environment(container);
        let version = env
            .get("ZAKURA_VERSION")
            .map(String::as_str)
            .unwrap_or("unknown");
        let last = match (self.network(), version) {
            ("mainnet", "1.9.0") => Some(3_660_343),
            ("mainnet", "1.9.3") => Some(3_678_627),
            ("mainnet", "1.10.0") => Some(3_728_739),
            ("mainnet", "1.11.0") => Some(3_752_904),
            _ => None,
        };
        let saved = self.store().root().join("last-height.json");
        let live = runtime["node"]["blocks"].as_u64();
        let height = live.or_else(|| {
            let record: Value = serde_json::from_slice(&std::fs::read(saved).ok()?).ok()?;
            if record["container_id"] == container["Id"] && !container["Id"].is_null() {
                record["height"].as_u64()
            } else {
                None
            }
        });
        // A pre-upgrade installation may have no cached height. An explicit
        // halt in this run proves expiry without supplying a made-up chain tip.
        let halted = last.is_some_and(|limit| self.logged_halt(container, limit));
        let state = if halted {
            "exceeded"
        } else {
            support(last, height)
        };
        let mismatch = runtime["consensus"]["state"] == "incompatible";
        let action = if mismatch || matches!(state, "approaching" | "reached" | "exceeded") {
            Some(if version == "1.9.0" {
                "Review the database upgrade with zovereign migrate --help."
            } else if self.network() == "testnet" {
                "Run zovereign --testnet update --check."
            } else {
                "Run zovereign update --check."
            })
        } else {
            None
        };
        json!({"network":self.network(),"zakura":version,"last_supported_block":last,
               "support":state,"halt_logged":halted,"height":height,"cached":live.is_none() && height.is_some(),
               "consensus":runtime["consensus"],"action":action})
    }

    fn logged_halt(&self, container: &Value, limit: u64) -> bool {
        let state = &container["State"];
        if state["Status"] != "exited" || state["ExitCode"] != 1 {
            return false;
        }
        let (Some(id), Some(started)) = (container["Id"].as_str(), state["StartedAt"].as_str())
        else {
            return false;
        };
        let expected =
            format!("Zakura refuses to run past the last supported Mainnet height {limit}.");
        self.docker()
            .output(&crate::docker::s(&[
                "logs", "--since", started, "--tail", "400", id,
            ]))
            .is_ok_and(|out| {
                out.status.success()
                    && [&out.stdout, &out.stderr]
                        .iter()
                        .any(|stream| String::from_utf8_lossy(stream).contains(&expected))
            })
    }

    pub(crate) fn remember_height(&self, report: &Value) {
        if let Some(h) = report["runtime"]["node"]["blocks"].as_u64() {
            let _ = atomic_json(
                &self.store().root().join("last-height.json"),
                &json!({"height":h,"container_id":report["container_id"]}),
            );
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn distinguishes_release_limit_from_activation() {
        for (height, state) in [
            (None, "unknown"),
            (Some(1), "supported"),
            (Some(19999), "approaching"),
            (Some(20000), "reached"),
            (Some(20001), "exceeded"),
        ] {
            assert_eq!(support(Some(20000), height), state);
        }
        assert_eq!(support(None, Some(20001)), "unknown");
    }
}
