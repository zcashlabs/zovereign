//! Offline format upgrades always target a separate empty volume.
use crate::{
    config::valid_name,
    docker::{s, Docker},
    error::bail,
    Result,
};
use anyhow::Context;
use serde_json::{json, Value};

pub(crate) fn legacy(i: &Value) -> Result<bool> {
    Ok(super::manager::compatibility(i)?
        == json!({"zakura":"1.9.0","database_major":"32","ztreamer":"v0.2.0"}))
}

/// An explicit immutable reference supplies Docker defaults only. It is never
/// started, retagged or substituted for the recorded container's identity.
pub(crate) fn source_template(docker: &Docker, current: &Value, reference: &str) -> Result<Value> {
    if current["State"]["Running"] != false
        || !matches!(
            current["State"]["Status"].as_str(),
            Some("exited" | "created")
        )
    {
        bail!("Only a stopped source can use --source-template");
    }
    let digest = reference
        .rsplit_once('@')
        .map_or(reference, |(_, digest)| digest);
    if !digest
        .strip_prefix("sha256:")
        .is_some_and(|s| s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit()))
    {
        bail!("Use a trusted image ID or digest for --source-template, never a mutable tag");
    }
    let template = docker
        .inspect("image", reference)?
        .context("Pull the original format-32 base image by digest first")?;
    if !legacy(&template)? || !legacy(current)? {
        bail!("Source template must match the format-32 runtime");
    }
    // Reject a base with different inherited environment rather than silently
    // converting one of its defaults into an override on the new image.
    let active = super::manager::environment(current);
    for (k, v) in super::manager::environment(&template) {
        if active.get(&k) != Some(&v) {
            bail!("Source template defaults differ at {k}. Restore the original image.");
        }
    }
    for key in ["WorkingDir", "User", "StopSignal"] {
        if current["Config"][key] != template["Config"][key] {
            bail!("Source template differs at {key}. Restore the original image.");
        }
    }
    Ok(template)
}

pub(crate) struct CopyPlan {
    pub volume: String,
    pub layout: Value,
    mounts: Vec<String>,
}

#[derive(PartialEq, Eq)]
pub(crate) enum Step {
    Check,
    Copy,
}

impl CopyPlan {
    pub(crate) fn new(docker: &Docker, current: &Value, volume: &str) -> Result<Self> {
        valid_name(volume)?;
        if !legacy(current)? {
            bail!("Only the 1.9.0 / format 32 / Ztreamer v0.2.0 Mainnet runtime can migrate");
        }
        docker
            .inspect("volume", volume)?
            .context("Create an empty destination volume first with docker volume create NAME")?;
        let filter = format!("volume={volume}");
        if !docker
            .run(&s(&["ps", "-aq", "--filter", &filter]))?
            .is_empty()
        {
            bail!("Destination volume already belongs to a container");
        }
        let mut layout = current.clone();
        let mut mounts = Vec::new();
        let entries = layout["Mounts"]
            .as_array_mut()
            .context("Missing source volume")?;
        for m in entries.iter_mut() {
            let dst = m["Destination"]
                .as_str()
                .context("Unknown mount destination")?;
            if dst != "/data" && !dst.starts_with("/data/") {
                continue;
            }
            if !matches!(dst, "/data" | "/data/ztreamer-index")
                || m["Type"] != "volume"
                || m["RW"] != true
            {
                bail!("Cannot safely copy custom mount at {dst}");
            }
            let src = m["Name"].as_str().context("Missing source volume name")?;
            valid_name(src)?;
            if src == volume {
                bail!("Keep the original volume separate from the migration copy");
            }
            let spec = current["HostConfig"]["Mounts"]
                .as_array()
                .into_iter()
                .flatten()
                .find(|v| v["Target"] == dst);
            let part = spec
                .and_then(|v| v["VolumeOptions"]["Subpath"].as_str())
                .unwrap_or("");
            if !part.is_empty() && !(dst == "/data/ztreamer-index" && part == "ztreamer-index") {
                bail!("Unsupported source volume subpath");
            }
            let mut mount = format!("type=volume,src={src},dst={dst},readonly,volume-nocopy");
            if !part.is_empty() {
                mount.push_str(&format!(",volume-subpath={part}"));
            }
            mounts.extend(s(&["--mount", &mount]));
            if dst == "/data" {
                m["Name"] = json!(volume);
            }
        }
        // The copy includes the nested index at the same path inside the new volume.
        entries.retain(|v| v["Destination"] != "/data/ztreamer-index");
        Ok(Self {
            volume: volume.into(),
            layout,
            mounts,
        })
    }

    pub(crate) fn execute(&self, docker: &Docker, image: &str, step: Step) -> Result<Value> {
        let mut args = s(&[
            "run",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
            "python3",
        ]);
        args.extend(self.mounts.clone());
        let access = if step == Step::Copy { "" } else { ",readonly" };
        args.extend(s(&["--mount",&format!("type=volume,src={},dst=/copy,volume-nocopy{access}",self.volume),
            image,"-c","import json,sys,stack; from pathlib import Path; print(json.dumps(stack.migration(Path('/data'),Path('/copy'),sys.argv[1]=='copy')))",
            if step == Step::Copy {"copy"}else{"check"}]));
        docker.json(&args)
    }
}
