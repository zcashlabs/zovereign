//! Installation lifecycle operations that retain the existing data volume.
use crate::{
    config::{valid_name, Config, Pending, Previous, StateStore, UpdateStage},
    docker::{s, Docker},
    doctor::{corruption, ContainerChecks, Diagnosis},
};
use crate::{error::bail, Result};
use anyhow::Context;
use serde_json::{json, Value};
use std::time::{SystemTime, UNIX_EPOCH};

pub mod address_history;
pub mod wallet_server;

/// The published image selected by setup unless the caller chooses another.
pub const DEFAULT_IMAGE: &str = "ghcr.io/zcashlabs/zovereign:latest";
/// Minimum CPU count required by Docker for a Zovereign node.
pub const MIN_CPUS: u64 = 4;
/// Minimum usable RAM in GiB required by Docker (a nominal 16 GiB VM reports less after kernel reservations).
pub const MIN_MEMORY_GIB: u64 = 15;
/// Minimum usable RAM in bytes required by Docker.
pub const MIN_MEMORY_BYTES: u64 = MIN_MEMORY_GIB * 1024_u64.pow(3);
/// Minimum free storage in GiB required on the data volume during setup.
pub const MIN_FREE_STORAGE_GIB: u64 = 700;
/// Minimum free storage in bytes required on the data volume during setup.
pub const MIN_FREE_STORAGE_BYTES: u64 = MIN_FREE_STORAGE_GIB * 1024_u64.pow(3);
/// Minimum free storage in GiB for a new public Testnet node, which syncs from peers.
/// A synced Testnet chain and index used 31 GiB in December 2026. This adds the 20 GiB
/// low-space reserve and room for growth.
pub const TESTNET_MIN_FREE_STORAGE_GIB: u64 = 60;
/// Supported Docker CPU architectures for the combined runtime image.
pub const SUPPORTED_ARCHITECTURES: &[&str] = &["x86_64", "amd64", "aarch64", "arm64"];
/// Maximum parallel HTTP range connections accepted by the snapshot downloader.
pub const MAX_DOWNLOAD_WORKERS: u8 = 16;
// Keep this approved runtime contract aligned with the root Dockerfile.
const SUPPORTED_ZAKURA_VERSION: &str = "1.11.0";
const SUPPORTED_DATABASE_MAJOR: &str = "35";
const SUPPORTED_ZTREAMER_VERSION: &str = "v0.4.5";
/// Earlier runtimes that share the supported database format, as
/// `(zakura, database_major, ztreamer)`. `update` replaces them in place, and
/// `rollback` may return to them, because neither changes the database.
const IN_PLACE_PREDECESSORS: &[(&str, &str, &str)] =
    &[("1.9.3", "35", "v0.4.3-nu8"), ("1.10.0", "35", "v0.4.4")];
const STATUS_SCRIPT: &str = "import json,pathlib,sys; sys.path.insert(0,'/opt/zovereign'); import stack; print(json.dumps(stack.status(pathlib.Path('/data'))) if hasattr(stack,'status') else json.dumps({'phase':'unknown','message':'This image predates structured status; use logs.'}))";
const CAPACITY_SCRIPT: &str = "import json,shutil,pathlib,platform; d=shutil.disk_usage('/data'); c=pathlib.Path('/proc/cpuinfo').read_text(); print(json.dumps({'free_bytes':d.free,'total_bytes':d.total,'cpu_compatible':platform.machine() not in ('x86_64','amd64') or all(any(x==f for x in c.split()) for f in ('bmi2','adx'))}))";

/// Concurrency limits configured on the managed wallet gRPC server.
#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize)]
pub struct WalletLimits {
    /// Maximum concurrent HTTP/2 streams per client connection (`--grpc-max-concurrent-streams`).
    pub max_active_rpcs: u16,
    /// Maximum concurrent `GetBlockRange` streams server-wide (`--max-concurrent-blockrange`).
    pub max_block_scans: u16,
}

/// Parameters for creating and starting a new managed node installation.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct SetupOptions<'a> {
    /// Runtime container image reference.
    pub image: &'a str,
    /// Whether to pull the image from its registry or require a local cached image.
    pub source: ImageSource,
    /// Name of the managed Docker container to create.
    pub container: &'a str,
    /// Name of the persistent Docker volume mounted at `/data`.
    pub volume: &'a str,
    /// Host loopback port published to container gRPC port `9067`.
    pub grpc_port: u16,
    /// Host port published to container Zcash P2P port `8233`.
    pub p2p_port: u16,
    /// Optional override for parallel snapshot range connections (`1..=16`).
    pub download_workers: Option<u8>,
}

#[derive(Debug)]
/// Coordinates one installation while retaining its data and recovery state.
pub struct Manager {
    docker: Docker,
    store: StateStore,
    network: Network,
}
/// How to read the container's log stream.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[non_exhaustive]
pub enum LogMode {
    /// Print the current tail and return.
    Tail,
    /// Continue streaming as new records arrive.
    Follow,
}

/// Where a requested runtime image must be obtained.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[non_exhaustive]
pub enum ImageSource {
    /// Pull the requested reference from its registry before inspecting it.
    Registry,
    /// Inspect an image already present on the selected Docker engine.
    Local,
}

/// The two public chains supported by the node supervisor.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Network {
    /// The default, production chain.
    Mainnet,
    /// Public Testnet with separate data and endpoints.
    Testnet,
}

impl Manager {
    /// Return the immutable Docker transport for this installation.
    pub fn docker(&self) -> &Docker {
        &self.docker
    }
    /// Return the installation's state store.
    pub fn store(&self) -> &StateStore {
        &self.store
    }

    /// Open installation management with a pinned context and an existing state directory.
    ///
    /// # Errors
    ///
    /// Returns an error if stored configuration is invalid or an explicit context conflicts with it.
    pub fn new(root: std::path::PathBuf, context: Option<String>) -> Result<Self> {
        Self::on_network(root, context, Network::Mainnet)
    }

    /// Select the network before opening any installation. Testnet has its own profile.
    ///
    /// # Errors
    /// Returns an error for an invalid profile or a conflicting context.
    pub fn on_network(
        root: std::path::PathBuf,
        context: Option<String>,
        network: Network,
    ) -> Result<Self> {
        let store = StateStore::new(if network == Network::Testnet {
            root.join("testnet")
        } else {
            root
        });
        let config = store.load()?;
        if let (Some(c), Some(ctx)) = (&config, &context) {
            if c.context != *ctx {
                bail!("Installation belongs to Docker context '{}'; use a different --config-dir for another host",c.context);
            }
        }
        Ok(Self {
            docker: Docker::new(context.or_else(|| config.map(|c| c.context))),
            store,
            network,
        })
    }
    /// Network bound to this profile.
    pub fn network(&self) -> &'static str {
        if self.network == Network::Testnet {
            "testnet"
        } else {
            "mainnet"
        }
    }

    fn check_network(&self, i: &Value) -> Result<()> {
        let env = environment(i);
        if self.network == Network::Testnet && crate::migration::legacy(i)? {
            bail!("The previous runtime supports Mainnet only");
        }
        if env
            .get("ZOVEREIGN_NETWORK")
            .map_or("mainnet", String::as_str)
            != self.network()
        {
            bail!("Container network differs from this profile. Select the right network before continuing.");
        }
        Ok(())
    }

    fn minimum_disk_gib(&self) -> u64 {
        match self.network {
            Network::Testnet => TESTNET_MIN_FREE_STORAGE_GIB,
            Network::Mainnet => MIN_FREE_STORAGE_GIB,
        }
    }

    /// Load the managed installation identity and its desired state.
    ///
    /// # Errors
    ///
    /// Returns an error if no installation exists or its record cannot be read.
    pub fn config(&self) -> Result<Config> {
        Ok(self
            .store
            .load()?
            .context("No managed installation. Run 'zovereign up' to set up a node, or 'zovereign adopt --container NAME' to manage an existing one.")?)
    }
    /// Read resource and identity information from the selected Docker engine.
    ///
    /// # Errors
    ///
    /// Returns an error when Docker is unavailable or its response is malformed.
    pub fn engine(&self) -> Result<Value> {
        self.docker.json(&s(&["info", "--format", "{{json .}}"]))
    }
    fn check_engine(&self, c: &Config) -> Result<()> {
        if self.engine()?["ID"].as_str() != Some(c.engine_id.as_str()) {
            bail!("Docker engine identity changed. Refusing to change a different machine's installation.");
        }
        Ok(())
    }
    /// Check the operating system, architecture and resources reported by Docker.
    ///
    /// # Errors
    ///
    /// Returns an error if the engine cannot be inspected; failed capacity checks appear in the report.
    pub fn preflight(&self) -> Result<Value> {
        let info = self.engine()?;
        let mut issues = Vec::new();
        let mut warnings = Vec::new();
        if info["OSType"] != "linux" {
            issues.push("Docker must run Linux containers".to_string());
        }
        let arch = info["Architecture"].as_str().unwrap_or("unknown");
        if !SUPPORTED_ARCHITECTURES.contains(&arch) {
            issues.push(format!("Unsupported Docker CPU architecture: {arch}"));
        }
        if info["NCPU"].as_u64().unwrap_or(0) < MIN_CPUS {
            issues.push(format!("Allocate at least {MIN_CPUS} CPUs to Docker"));
        }
        // A nominal 16 GiB VM reports less usable RAM after kernel reservations.
        if info["MemTotal"].as_u64().unwrap_or(0) < MIN_MEMORY_BYTES {
            issues.push(format!(
                "Allocate 16 GiB RAM to Docker (at least {MIN_MEMORY_GIB} GiB usable)"
            ));
        }
        if info["Driver"] == "vfs" {
            warnings
                .push("The vfs storage driver can use substantial extra disk space".to_string());
        }
        let disk = self.detect_local_storage(&info);
        let minimum = self.minimum_disk_gib();
        let storage_note = match disk {
            Some(space) => {
                if space.free_bytes < minimum * 1024_u64.pow(3) {
                    issues.push(format!(
                        "Free up space on the Docker data volume (at least {minimum} GiB free required; 1 TB SSD recommended)"
                    ));
                }
                "Checked on the Docker data volume; plan for a 1 TB SSD."
            }
            None => "Checked on the data volume during setup; plan for a 1 TB SSD.",
        };
        Ok(json!({
            "ready": issues.is_empty(),
            "network": self.network(),
            "minimum_disk_gib":minimum,
            "engine_id": info["ID"],
            "os": info["OSType"],
            "architecture": arch,
            "cpus": info["NCPU"],
            "memory_bytes": info["MemTotal"],
            "storage_free_bytes": disk.map(|space| space.free_bytes),
            "storage_total_bytes": disk.map(|space| space.total_bytes),
            "issues": issues,
            "warnings": warnings,
            "storage": if self.network==Network::Testnet {format!("Separate Testnet storage, synced from peers. Plan for at least {TESTNET_MIN_FREE_STORAGE_GIB} GiB free.")} else {storage_note.to_owned()},
        }))
    }
    fn detect_local_storage(&self, info: &Value) -> Option<DiskSpace> {
        if !cfg!(target_os = "linux") {
            return None;
        }
        let root_dir = info["DockerRootDir"]
            .as_str()
            .filter(|path| path.starts_with('/'))?;
        let os_name = info["OperatingSystem"].as_str().unwrap_or("");
        let kernel = info["KernelVersion"].as_str().unwrap_or("");
        if is_vm_backed_docker(os_name, kernel) {
            return None;
        }
        if !self
            .docker
            .endpoint()
            .is_some_and(|host| host.starts_with("unix://"))
        {
            return None;
        }
        let root_path = std::path::Path::new(root_dir);
        let volumes_path = root_path.join("volumes");
        query_path_disk_space(&volumes_path).or_else(|| query_path_disk_space(root_path))
    }
    /// Create and start the runtime after validating resources on the Docker host.
    /// Registry mode refreshes the reference; local mode requires a cached image.
    /// Both modes validate the supported versions and create by immutable image ID.
    ///
    /// # Errors
    ///
    /// Returns an error for failed checks, conflicting installations or Docker and state-write failures. Existing volumes are retained.
    pub fn setup(
        &self,
        image: &str,
        source: ImageSource,
        container: &str,
        volume: &str,
        grpc_port: u16,
        p2p_port: u16,
    ) -> Result<Value> {
        self.setup_with_options(&SetupOptions {
            image,
            source,
            container,
            volume,
            grpc_port,
            p2p_port,
            download_workers: None,
        })
    }

    /// Create and start the runtime with explicit setup options, including optional
    /// snapshot download concurrency overrides.
    ///
    /// # Errors
    ///
    /// Returns an error for invalid option bounds, failed checks, conflicting installations
    /// or Docker and state-write failures. Existing volumes are retained.
    pub fn setup_with_options(&self, options: &SetupOptions<'_>) -> Result<Value> {
        self.setup_inner(options, None)
    }

    /// Create and start the runtime with explicit setup options and a preflight report
    /// already obtained from [`Self::preflight`], avoiding a redundant Docker engine
    /// inspection while still re-verifying locks, configuration, and container absence.
    ///
    /// # Errors
    ///
    /// Returns an error for invalid option bounds, failed or mismatched preflight checks,
    /// conflicting installations, or Docker and state-write failures. Existing volumes are
    /// retained.
    pub fn setup_with_preflight(
        &self,
        options: &SetupOptions<'_>,
        preflight_report: Value,
    ) -> Result<Value> {
        self.setup_inner(options, Some(preflight_report))
    }

    fn setup_inner(
        &self,
        options: &SetupOptions<'_>,
        preflight_report: Option<Value>,
    ) -> Result<Value> {
        let &SetupOptions {
            image,
            source,
            container,
            volume,
            grpc_port,
            p2p_port,
            download_workers,
        } = options;
        let _lock = self.store.lock()?;
        valid_name(container)?;
        valid_name(volume)?;
        if grpc_port == 0 || p2p_port == 0 || grpc_port == p2p_port {
            bail!("Use two distinct, nonzero ports");
        }
        if let Some(workers) = download_workers {
            if !(1..=MAX_DOWNLOAD_WORKERS).contains(&workers) {
                bail!("DOWNLOAD_WORKERS must be between 1 and {MAX_DOWNLOAD_WORKERS}");
            }
        }
        if self.store.load()?.is_some() {
            bail!("Installation already configured; use start, status, or update");
        }
        if std::env::var_os("DOCKER_HOST").is_some() && self.docker.context.is_none() {
            bail!("Create/select a named Docker context or pass --context when using DOCKER_HOST");
        }
        let report = match preflight_report {
            Some(report) => report,
            None => self.preflight()?,
        };
        if report["ready"] != true {
            bail!("Machine checks failed: {}", report["issues"]);
        }
        if let Some(network) = report["network"].as_str() {
            if network != self.network() {
                bail!("Preflight report network '{network}' does not match this profile");
            }
        }
        let engine_id = text(&report["engine_id"])?;
        let context = match &self.docker.context {
            Some(c) => c.clone(),
            None => self.docker.run(&s(&["context", "show"]))?,
        };
        let d = Docker {
            context: Some(context.clone()),
            ..self.docker.clone()
        };
        if d.inspect("container", container)?.is_some() {
            bail!("Container {container} exists. Use 'zovereign adopt --container {container}' to preserve its settings.");
        }

        if source == ImageSource::Registry {
            d.pull(image)?;
        }
        let image_info = d
            .inspect("image", image)?
            .context("Setup image unavailable on the selected Docker engine")?;
        validate_supported_runtime(&image_info)?;
        let image_id = text(&image_info["Id"])?;
        d.run(&s(&["volume", "create", volume]))?;

        let capacity = match self.local_fresh_volume_capacity(&report, &d, volume) {
            Some(local) => local,
            None => {
                let volume_check = format!(
                    "import stack,pathlib;stack.check_volume(pathlib.Path('/data'));{CAPACITY_SCRIPT}"
                );
                d.json(&s(&[
                    "run",
                    "--rm",
                    "--network",
                    "none",
                    "--mount",
                    &format!("type=volume,src={volume},dst=/data,readonly,volume-nocopy"),
                    "-e",
                    &format!("ZOVEREIGN_NETWORK={}", self.network()),
                    "--entrypoint",
                    "python3",
                    &image_id,
                    "-c",
                    &volume_check,
                ]))?
            }
        };
        if capacity["cpu_compatible"] != true {
            bail!("The Docker VM's x86 CPU needs BMI2 and ADX; choose a supported CPU or portable runtime build");
        }
        // A conservative initial gate, not an exact estimate of future chain growth.
        let minimum = self.minimum_disk_gib();
        if capacity["free_bytes"].as_u64().unwrap_or(0) < minimum * 1024_u64.pow(3) {
            let available = capacity["free_bytes"].as_u64().map_or_else(
                || "unknown free space".to_owned(),
                |bytes| format!("{} GiB free", bytes / 1024_u64.pow(3)),
            );
            bail!("Setup needs at least {minimum} GiB free on the data volume. Volume {volume} has {available}. Expand the volume and rerun setup.");
        }
        let c = Config {
            schema_version: 1,
            context,
            engine_id,
            container: container.into(),
            volume: volume.into(),
            image: image_id.clone(),
            desired_running: false,
            previous: None,
            pending: None,
        };
        let mut args = s(&[
            "create",
            "--name",
            container,
            "--label",
            "io.zovereign.managed=1",
            "--restart",
            "unless-stopped",
            "--stop-timeout",
            "120",
            "--log-driver",
            "json-file",
            "--log-opt",
            "max-size=20m",
            "--log-opt",
            "max-file=3",
            "--mount",
            &format!("type=volume,src={volume},dst=/data"),
            "-p",
            &format!("{p2p_port}:8233"),
            "-p",
            &format!("127.0.0.1:{grpc_port}:9067"),
        ]);
        if self.network == Network::Testnet {
            args.extend(s(&["-e", "ZOVEREIGN_NETWORK=testnet"]));
        }
        if let Some(workers) = download_workers {
            args.extend(s(&["-e", &format!("DOWNLOAD_WORKERS={workers}")]));
        }
        args.push(image_id);
        d.run(&args)?;
        // Persist before start: an interrupted start is resumable through `start`.
        self.store.save(&c)?;
        d.run(&s(&["start", container]))?;
        self.store.save(&Config {
            desired_running: true,
            ..c
        })?;
        if self.network == Network::Testnet {
            return Ok(
                json!({"installed":true,"network":"testnet","capacity":capacity,"next":"Run 'zovereign --testnet status --watch' to follow peer sync."}),
            );
        }
        Ok(
            json!({"installed":true,"capacity":capacity,"next":"Run 'zovereign status --watch' to follow snapshot restoration and synchronization."}),
        )
    }

    fn local_fresh_volume_capacity(
        &self,
        preflight_report: &Value,
        docker: &Docker,
        volume: &str,
    ) -> Option<Value> {
        if !cfg!(target_os = "linux") {
            return None;
        }
        // `preflight` only populates `storage_free_bytes` on a non-VM local `unix://` Linux engine.
        preflight_report["storage_free_bytes"].as_u64()?;
        let arch = preflight_report["architecture"].as_str()?;
        let volume_info = docker.inspect("volume", volume).ok()??;
        let cpuinfo = std::fs::read_to_string("/proc/cpuinfo").ok()?;
        local_volume_capacity_from(arch, &volume_info, &cpuinfo, query_path_disk_space)
    }
    /// Record an existing combined runtime without changing its settings or data.
    ///
    /// # Errors
    ///
    /// Returns an error if the container identity, writable data volume or stored configuration is unsuitable.
    pub fn adopt(&self, name: &str) -> Result<Value> {
        let _lock = self.store.lock()?;
        if self.store.load()?.is_some() {
            bail!("An installation is already configured");
        }
        valid_name(name)?;
        let i = self
            .docker
            .inspect("container", name)?
            .context("Container does not exist")?;
        self.check_network(&i)?;
        let volume = validate_installation(&i)?;
        let info = self.engine()?;
        let context = match &self.docker.context {
            Some(c) => c.clone(),
            None => self.docker.run(&s(&["context", "show"]))?,
        };
        if std::env::var_os("DOCKER_HOST").is_some() && self.docker.context.is_none() {
            bail!("Pass a named --context to adopt a DOCKER_HOST deployment");
        }
        let c = Config {
            schema_version: 1,
            context,
            engine_id: text(&info["ID"])?,
            container: name.into(),
            volume,
            image: text(&i["Image"])?,
            desired_running: i["State"]["Running"] == true,
            previous: None,
            pending: None,
        };
        self.store.save(&c)?;
        Ok(json!({"adopted":name,"data_preserved":true,"configuration_preserved":true}))
    }
    fn installation(&self, c: &Config) -> Result<Value> {
        self.check_engine(c)?;
        let i = self
            .docker
            .inspect("container", &c.container)?
            .context("Managed container is missing; run doctor")?;
        self.check_network(&i)?;
        if validate_installation(&i)? != c.volume {
            bail!("Container volume differs from the managed installation");
        }
        Ok(i)
    }
    /// Observe process state, health and structured bootstrap progress without starting services.
    ///
    /// # Errors
    ///
    /// Returns an error if installation identity cannot be verified; unavailable runtime progress is represented in the report.
    pub fn status(&self) -> Result<Value> {
        let c = self.config()?;
        let i = self.installation(&c)?;
        let running = i["State"]["Running"] == true;
        let runtime = if running {
            self.docker
                .json(&s(&["exec", &c.container, "python3", "-c", STATUS_SCRIPT]))
                .unwrap_or_else(|e| json!({"phase":"unknown","error":e.to_string()}))
        } else {
            json!({"phase":"stopped"})
        };
        let readiness = self.readiness(&i, &runtime);
        Ok(
            json!({"schema_version":1,"readiness":readiness,"container_id":i["Id"],"context":c.context,"container":c.container,"image":i["Image"],"state":i["State"]["Status"],"health":i["State"]["Health"]["Status"],"desired_running":c.desired_running,"restart_count":i["RestartCount"],"runtime":runtime,"pending_operation":c.pending}),
        )
    }
    /// Check the actual compact-block serving path of a running installation.
    ///
    /// # Errors
    ///
    /// Returns an error for transport or identity failures; a failing readiness probe returns a report with ready set to false.
    pub fn health(&self) -> Result<Value> {
        let c = self.config()?;
        let i = self.installation(&c)?;
        if i["State"]["Running"] != true {
            return Ok(
                json!({"ready":false,"reason":"Container is stopped","readiness":self.readiness(&i,&Value::Null)}),
            );
        }
        let out = self.docker.output(&s(&[
            "exec",
            &c.container,
            "python3",
            "/opt/zovereign/stack.py",
            "health",
        ]))?;
        let readiness = self.status()?["readiness"].clone();
        Ok(
            json!({"ready":out.status.success() && readiness["support"]!="exceeded" && readiness["consensus"]["state"]!="incompatible","readiness":readiness,"message":String::from_utf8_lossy(&out.stdout).trim(),"error":String::from_utf8_lossy(&out.stderr).trim()}),
        )
    }
    /// Start the existing container and record the intention to keep it running.
    ///
    /// # Errors
    ///
    /// Returns an error if an update is pending or Docker or state operations fail.
    pub fn start(&self) -> Result<Value> {
        let _lock = self.store.lock()?;
        let mut c = self.config()?;
        self.installation(&c)?;
        if c.pending.is_some() {
            bail!("An update was interrupted. Run doctor and repair --action rollback first.");
        }
        self.docker.run(&s(&["start", &c.container]))?;
        c.desired_running = true;
        self.store.save(&c)?;
        Ok(json!({"started":c.container,"data_preserved":true}))
    }
    /// Record an intentional stop before gracefully shutting down the runtime.
    ///
    /// # Errors
    ///
    /// Returns an error if identity checks, state writes or shutdown fail. Data volumes are retained.
    pub fn stop(&self) -> Result<Value> {
        let _lock = self.store.lock()?;
        let mut c = self.config()?;
        self.installation(&c)?;
        if let Ok(status) = self.status() {
            self.remember_height(&status);
        }
        // Record intention before stopping so the monitor cannot undo it.
        c.desired_running = false;
        self.store.save(&c)?;
        self.docker.run(&s(&["stop", "-t", "120", &c.container]))?;
        Ok(json!({"stopped":c.container,"data_preserved":true}))
    }
    /// Read one CPU and memory observation from the managed Docker container.
    ///
    /// # Errors
    ///
    /// Returns an error if identity checks, statistics collection or response decoding fail.
    pub fn stats(&self) -> Result<Value> {
        let c = self.config()?;
        self.installation(&c)?;
        self.docker.json(&s(&[
            "stats",
            "--no-stream",
            "--format",
            "{{json .}}",
            &c.container,
        ]))
    }
    /// Print the current log tail or follow subsequent records according to the requested mode.
    ///
    /// # Errors
    ///
    /// Returns an error if identity checks or Docker log streaming fail.
    pub fn logs(&self, mode: LogMode, tail: u32) -> Result<()> {
        let c = self.config()?;
        self.installation(&c)?;
        let mut args = s(&["logs", "--tail", &tail.to_string()]);
        if mode == LogMode::Follow {
            args.push("--follow".into());
        }
        args.push(c.container);
        // Stream without buffering potentially unbounded logs. Human logs use stderr.
        self.docker.stream(&args)
    }
    /// Describe wallet bindings on the Docker host and the required transport.
    ///
    /// # Errors
    ///
    /// Returns an error if the managed container cannot be verified.
    pub fn connect(&self) -> Result<Value> {
        let c = self.config()?;
        let i = self.installation(&c)?;
        let e = environment(&i);
        Ok(
            json!({"network":self.network(),"bindings":i["HostConfig"]["PortBindings"]["9067/tcp"],"tls":e.contains_key("TLS_CERT"),"docker_context":c.context,"instructions":"Bindings are on the Docker host. For localhost access use a wallet supporting custom servers. For another device use a trusted tunnel or TLS; never expose plaintext gRPC publicly."}),
        )
    }
    /// Discover the live loopback socket for a wallet on the Docker host.
    ///
    /// # Errors
    /// Rejects remote contexts, routed networks, publicly published wallet/RPC ports,
    /// native TLS backends, and installations without a live loopback mapping.
    pub fn local_wallet_backend(&self) -> Result<std::net::SocketAddr> {
        let c = self.config()?;
        let contexts = self.docker.json(&s(&["context", "inspect", &c.context]))?;
        if !contexts[0]["Endpoints"]["docker"]["Host"]
            .as_str()
            .is_some_and(|h| h.starts_with("unix:///"))
        {
            bail!("Run guided connect on the Docker host using its local Unix socket context");
        }
        let i = self.installation(&c)?;
        if i["State"]["Running"] != true {
            bail!("Start your node before connecting a wallet");
        }
        if environment(&i)
            .get("TLS_CERT")
            .is_some_and(|cert| !cert.is_empty())
        {
            bail!("This installation already manages TLS. Use connect --test https://HOST:PORT with its certificate hostname");
        }
        let networks = i["NetworkSettings"]["Networks"]
            .as_object()
            .context("Cannot verify the node's Docker networks")?;
        if networks.is_empty() {
            bail!("Cannot verify an empty network configuration");
        }
        for attachment in networks.values() {
            let id = attachment["NetworkID"]
                .as_str()
                .filter(|s| !s.is_empty())
                .context("Missing Docker network identity")?;
            let network = self
                .docker
                .inspect("network", id)?
                .context("Docker network disappeared")?;
            let options = &network["Options"];
            if network["Driver"] != "bridge"
                || ["ipv4", "ipv6"].iter().any(|family| {
                    options[format!("com.docker.network.bridge.gateway_mode_{family}")]
                        .as_str()
                        .is_some_and(|m| m != "nat")
                })
                || options["com.docker.network.bridge.trusted_host_interfaces"]
                    .as_str()
                    .is_some_and(|s| !s.is_empty())
            {
                bail!("Guided connections require an ordinary NAT bridge without direct-routing overrides");
            }
        }
        let ports = &i["NetworkSettings"]["Ports"];
        let mut live = Vec::new();
        for name in ["9067/tcp", "8232/tcp"] {
            for bindings in [&i["HostConfig"]["PortBindings"][name], &ports[name]] {
                if bindings.is_null() {
                    continue;
                }
                for bind in bindings
                    .as_array()
                    .context("Invalid Docker port bindings")?
                {
                    let ip: std::net::IpAddr = bind["HostIp"]
                        .as_str()
                        .context("Missing bind address")?
                        .parse()
                        .context("Wallet and RPC ports must have explicit loopback addresses")?;
                    if !ip.is_loopback() {
                        bail!("Wallet and RPC ports must be bound exclusively to loopback");
                    }
                }
            }
        }
        for bind in ports["9067/tcp"]
            .as_array()
            .context("No live wallet port binding")?
        {
            let ip = bind["HostIp"]
                .as_str()
                .context("Missing wallet address")?
                .parse()
                .context("Invalid wallet address")?;
            let port: u16 = bind["HostPort"]
                .as_str()
                .context("Missing wallet port")?
                .parse()
                .context("Invalid wallet port")?;
            if port != 0 {
                live.push(std::net::SocketAddr::new(ip, port));
            }
        }
        live.sort_by_key(|addr| !addr.is_ipv4());
        live.into_iter()
            .next()
            .context("No usable published wallet port")
            .map_err(Into::into)
    }

    /// Return the validated wallet concurrency limits configured on the managed container.
    ///
    /// # Errors
    ///
    /// Returns an error if the managed runtime cannot be verified or has invalid concurrency limit overrides.
    pub fn local_wallet_limits(&self) -> Result<WalletLimits> {
        let c = self.config()?;
        let i = self.installation(&c)?;
        parse_wallet_limits(&environment(&i))
    }

    /// Collect actionable observations without modifying services or databases.
    ///
    /// # Errors
    ///
    /// Returns an error if installation identity or required Docker observations cannot be read.
    pub fn doctor(&self) -> Result<Value> {
        Ok(self.diagnose()?.summary())
    }

    /// Inspect the engine, managed container, mounted storage and recent logs without changing them.
    ///
    /// # Errors
    /// Returns an error if identity or available Docker observations cannot be verified.
    pub fn diagnose(&self) -> Result<Diagnosis> {
        let config = self.config()?;
        self.check_engine(&config)?;
        let Some(i) = self.docker.inspect("container", &config.container)? else {
            return Ok(Diagnosis {
                config,
                container: None,
                readiness: Value::Null,
            });
        };
        self.check_network(&i)?;
        if validate_installation(&i)? != config.volume {
            bail!("Container volume differs from the managed installation");
        }
        let state = &i["State"];
        let running = state["Running"] == true;
        let free_bytes = if running {
            let capacity = self.docker.json(&s(&[
                "exec",
                &config.container,
                "python3",
                "-c",
                CAPACITY_SCRIPT,
            ]))?;
            capacity["free_bytes"].as_u64()
        } else {
            None
        };
        let logs = self
            .docker
            .output(&s(&["logs", "--tail", "200", &config.container]))?;
        if !logs.status.success() {
            bail!(
                "Docker logs failed: {}",
                String::from_utf8_lossy(&logs.stderr).trim()
            );
        }
        let checks = ContainerChecks {
            running,
            free_bytes,
            oom_killed: state["OOMKilled"] == true,
            memory_limit: i["HostConfig"]["Memory"].as_u64().filter(|n| *n > 0),
            error: state["Error"]
                .as_str()
                .filter(|s| !s.is_empty())
                .map(str::to_owned),
            health: state["Health"]["Status"].as_str().map(str::to_owned),
            corruption: corruption(&logs.stdout, &logs.stderr),
            address_history: if running {
                Some(self.address_history_in(&config.container)?)
            } else {
                None
            },
            wallet_server: wallet_server::state(&i),
        };
        Ok(Diagnosis {
            config,
            container: Some(checks),
            readiness: self.status()?["readiness"].clone(),
        })
    }

    /// Preserve the stopped wallet index so the next explicit start can build a fresh one.
    ///
    /// # Errors
    /// Refuses running or mismatched installations, pending updates, nested index mounts and busy volumes.
    pub fn preserve_wallet_index(&self) -> Result<Value> {
        let _lock = self.store.lock()?;
        let c = self.config()?;
        let container = self.installation(&c)?;
        if c.pending.is_some() {
            bail!("Resolve the interrupted update before repairing the wallet index");
        }
        if c.desired_running
            || container["State"]["Running"] != false
            || container["State"]["Status"] != "exited"
        {
            bail!("Run 'zovereign stop' and wait for the node to stop before repairing the wallet index");
        }
        let host = &container["HostConfig"];
        let uses_subpath = host["Mounts"]
            .as_array()
            .into_iter()
            .flatten()
            .any(|mount| {
                mount["Target"] == "/data"
                    && mount["VolumeOptions"]["Subpath"]
                        .as_str()
                        .is_some_and(|p| !p.is_empty())
            });
        if uses_subpath
            || host["VolumesFrom"]
                .as_array()
                .is_some_and(|v| !v.is_empty())
        {
            bail!("The container uses a volume subpath or inherited mounts. Inspect its data layout before offline repair");
        }
        if container["Mounts"]
            .as_array()
            .into_iter()
            .flatten()
            .any(|mount| {
                mount["Destination"].as_str().is_some_and(|dst| {
                    dst == "/data/.stack.lock"
                        || std::path::Path::new(dst).starts_with("/data/ztreamer-index")
                })
            })
        {
            bail!("The wallet index or its lock has a separate mount. Inspect the volume layout before offline repair");
        }
        valid_name(&c.volume)?;
        self.docker.json(&s(&[
            "run",
            "--rm",
            "--pull",
            "never",
            "--network",
            "none",
            "--read-only",
            "--user",
            "10001:10001",
            "--mount",
            &format!("type=volume,src={},dst=/data,volume-nocopy", c.volume),
            "--entrypoint",
            "python3",
            text(&container["Image"])?.as_str(),
            "-c",
            include_str!("preserve-index.py"),
        ]))
    }

    /// Restart a runtime that is intended to run and has no pending update.
    ///
    /// # Errors
    ///
    /// Returns an error for an intentional stop, pending update, identity failure or unsuccessful restart.
    pub fn restart(&self) -> Result<Value> {
        let _lock = self.store.lock()?;
        let c = self.config()?;
        self.installation(&c)?;
        if !c.desired_running || c.pending.is_some() {
            bail!("Installation is intentionally stopped or has a pending update; use start or rollback explicitly");
        }
        self.docker
            .run(&s(&["restart", "-t", "120", &c.container]))?;
        Ok(json!({"restarted":c.container,"data_preserved":true}))
    }
    /// Pull a candidate image and compare it with the running image contract.
    ///
    /// # Errors
    ///
    /// Returns an error if image retrieval, identity verification or metadata validation fails.
    pub fn updates(&self, image: &str, source: ImageSource) -> Result<Value> {
        let c = self.config()?;
        let i = self.installation(&c)?;
        if source == ImageSource::Registry {
            self.docker.pull(image)?;
        }
        let target = self
            .docker
            .inspect("image", image)?
            .context("Update image missing")?;
        let old = self.docker.inspect("image", &text(&i["Image"])?)?;
        if old.is_none() && i["Image"] != c.image {
            bail!("Container image differs from the saved installation");
        }
        // A stopped container still records the effective service versions. This
        // fallback permits comparison only, never an ordinary update.
        let old_contract = compatibility(old.as_ref().unwrap_or(&i))?;
        let new_contract = compatibility(&target)?;
        Ok(json!({
            "available": i["Image"] != target["Id"], "current_image": i["Image"],
            "current_image_available": old.is_some(), "target_image": target["Id"],
            "compatible": old.is_some() && in_place(&old_contract, &new_contract),
            "current_contract": old_contract, "target_contract": new_contract, "image":image
        }))
    }
    /// Replace a compatible runtime while retaining its old container and durable recovery journal.
    ///
    /// # Errors
    ///
    /// Returns an error if compatibility or configuration cannot be preserved, or a Docker or journal operation fails. An interrupted transition remains recoverable.
    pub fn update(&self, image: &str, source: ImageSource) -> Result<Value> {
        let _lock = self.store.lock()?;
        let c = self.config()?;
        let i = self.installation(&c)?;
        if c.pending.is_some() || c.previous.is_some() {
            bail!("Resolve the previous update first: rollback, or 'update --accept' after verifying health");
        }
        if source == ImageSource::Registry {
            self.docker.pull(image)?;
        }
        let target = self
            .docker
            .inspect("image", image)?
            .context("Target image not available")?;
        let old_image = self
            .docker
            .inspect("image", text(&i["Image"])?.as_str())?
            .context("Current image missing")?;
        let contract = compatibility(&old_image)?;
        if i["HostConfig"]["Mounts"]
            .as_array()
            .into_iter()
            .flatten()
            .any(|mount| {
                mount["VolumeOptions"]["Subpath"]
                    .as_str()
                    .is_some_and(|value| !value.is_empty())
            })
        {
            bail!("A regular update cannot preserve a volume subpath. Use the reviewed copy migration for format 32.");
        }
        let target_contract = compatibility(&target)?;
        if in_place(&target_contract, &contract) && contract != target_contract {
            bail!("This image has an older runtime ({target_contract}). Update never downgrades; running installation was not stopped. While the previous container is retained, use 'update --rollback'.");
        }
        if !in_place(&contract, &target_contract) {
            bail!("Bundled versions/database contract differ. A reviewed migration is required; running installation was not stopped.");
        }
        if target["Id"] == i["Image"] {
            return Ok(json!({"updated":false,"reason":"Already using this image"}));
        }
        self.replace(c, &i, &old_image, &target, contract, None)
    }

    /// Inspect the source and target while locked and copy only after explicit approval.
    ///
    /// # Errors
    /// Refuses an unsupported runtime, unsafe layout, insufficient space or failed copy.
    pub fn migrate(
        &self,
        image: &str,
        volume: &str,
        source_template: Option<&str>,
        approve: impl FnOnce(&Value) -> Result<bool>,
    ) -> Result<Value> {
        let _lock = self.store.lock()?;
        let c = self.config()?;
        let i = self.installation(&c)?;
        if self.network == Network::Testnet || c.previous.is_some() || c.pending.is_some() {
            bail!("Migration needs Mainnet and a resolved update journal");
        }
        let target = self
            .docker
            .inspect("image", image)?
            .context("Build or pull the target image first")?;
        validate_supported_runtime(&target)?;
        if i["Image"] != c.image || target["Id"] == i["Image"] {
            bail!("Source identity or version differs from the saved runtime");
        }
        let original = self.docker.inspect("image", &c.image)?;
        let available = original.is_some();
        let old = match (original, source_template) {
            (Some(_), Some(_)) => bail!("The original image is available. Omit --source-template."),
            (None, Some(reference)) => Some(crate::migration::source_template(
                &self.docker,
                &i,
                reference,
            )?),
            (image, None) => image,
        };
        let contract = compatibility(&i)?;
        let plan = crate::migration::CopyPlan::new(&self.docker, &i, volume)?;
        let image_id = text(&target["Id"])?;
        if let Some(source) = &old {
            if contract != compatibility(source)? {
                bail!("Source versions differ from the saved runtime");
            }
            recreate_args(&plan.layout, source, &image_id, &c.container)?;
        }
        let mut report = plan.execute(&self.docker, &image_id, crate::migration::Step::Check)?;
        report["source_image_available"] = json!(available);
        report["source_template"] = json!(source_template);
        report["can_migrate"] = json!(old.is_some() && report["sufficient_space"] == true);
        if old.is_none() {
            report["next"] = json!("Restore the original image or, for a stopped node only, check again with --source-template and the trusted format-32 base image digest.");
        }
        report["volume"] = json!(volume);
        report["source_volume"] = json!(c.volume);
        report["target_image"] = json!(image_id);
        report["downtime"]=json!("Offline copy plus database conversion and catch-up. Original volumes retained for recovery.");
        let Some(old) = old else {
            return Ok(report);
        };
        if report["can_migrate"] != true || !approve(&report)? {
            return Ok(report);
        }
        // Do not use stale metadata if the source was restarted during the prompt.
        let fresh = self.installation(&c)?;
        if ["Id", "Image", "HostConfig", "Config", "Mounts"]
            .iter()
            .any(|&key| i[key] != fresh[key])
            || ["Running", "StartedAt", "Status"]
                .iter()
                .any(|&key| i["State"][key] != fresh["State"][key])
        {
            bail!("Container changed during preflight. Run migrate --check again.");
        }
        self.replace(c, &i, &old, &target, contract, Some(plan))
    }

    fn replace(
        &self,
        mut c: Config,
        i: &Value,
        old_image: &Value,
        target: &Value,
        contract: Value,
        copy: Option<crate::migration::CopyPlan>,
    ) -> Result<Value> {
        let layout = copy.as_ref().map_or(i, |p| &p.layout);
        let args = recreate_args(
            layout,
            old_image,
            text(&target["Id"])?.as_str(),
            &c.container,
        )?;
        let old_id = text(&i["Id"])?;
        let was_running = i["State"]["Running"] == true;
        let policy = text(&i["HostConfig"]["RestartPolicy"]["Name"])?;
        c.previous = Some(Previous {
            container_id: old_id.clone(),
            image_id: text(&i["Image"])?,
            compatibility: contract,
            restart_policy: policy,
            restore_stopped: copy.is_some() && !was_running,
            source_volume: copy
                .as_ref()
                .map(|plan| std::mem::replace(&mut c.volume, plan.volume.clone())),
        });
        let mut pending = Pending {
            stage: UpdateStage::Prepared,
            old_id: old_id.clone(),
            new_image: text(&target["Id"])?,
            was_running,
        };
        c.pending = Some(pending.clone());
        self.store.save(&c)?;
        // Stop and disable restart of the retained container before a replacement
        // can open the volume. The journal survives a crash at any later step.
        if was_running || copy.is_none() {
            self.docker.run(&s(&["stop", "-t", "120", &old_id]))?;
        }
        if copy.is_some() && !was_running {
            c.desired_running = false;
        }
        if i["HostConfig"]["RestartPolicy"]["Name"] != "no" {
            self.docker
                .run(&s(&["update", "--restart", "no", &old_id]))?;
        }
        self.docker.run(&s(&[
            "rename",
            &old_id,
            &format!("{}-previous-{}", c.container, epoch()),
        ]))?;
        pending.stage = UpdateStage::OldRetained;
        c.pending = Some(pending.clone());
        self.store.save(&c)?;
        if let Some(plan) = copy {
            plan.execute(
                &self.docker,
                &pending.new_image,
                crate::migration::Step::Copy,
            )
            .context(
                "Copy failed. Use repair --action rollback before retrying with a new empty volume",
            )?;
        }
        self.docker.run(&args)?;
        pending.stage = UpdateStage::ReplacementCreated;
        c.pending = Some(pending);
        self.store.save(&c)?;
        if was_running {
            self.docker.run(&s(&["start", &c.container]))?;
        }
        c.image = text(&target["Id"])?;
        c.pending = None;
        self.store.save(&c)?;
        Ok(
            json!({"updated":true,"readiness_pending":was_running,"previous_retained":true,"next":"Check health, then 'zovereign update --accept'; use rollback if needed."}),
        )
    }
    /// Accept a verified replacement and remove only its retained stopped predecessor.
    ///
    /// # Errors
    ///
    /// Returns an error if an update is pending, the running replacement is unready or container/state operations fail.
    pub fn accept_update(&self) -> Result<Value> {
        let _lock = self.store.lock()?;
        let mut c = self.config()?;
        self.installation(&c)?;
        if c.pending.is_some() {
            bail!("Resolve interrupted update before acceptance");
        }
        let p = c.previous.clone().context("No previous update")?;
        if c.desired_running || p.source_volume.is_some() {
            let report = self.health()?;
            if report["ready"] != true {
                bail!("New runtime is not ready; previous container retained");
            }
            if p.source_volume.is_some() && report["readiness"]["consensus"]["state"] != "matched" {
                bail!("Verify consensus and wallet readiness before accepting the migration");
            }
        }
        if let Some(old) = self.docker.inspect("container", &p.container_id)? {
            if old["State"]["Running"] == true {
                bail!("Previous container is unexpectedly running");
            }
            self.docker.run(&s(&["rm", &p.container_id]))?;
        }
        c.previous = None;
        self.store.save(&c)?;
        Ok(json!({"accepted":true,"volume_preserved":true}))
    }
    /// Restore the retained compatible runtime while keeping a failed replacement for diagnosis.
    ///
    /// # Errors
    ///
    /// Returns an error for missing recovery state, incompatible data contracts or Docker/state failures.
    pub fn rollback(&self) -> Result<Value> {
        let _lock = self.store.lock()?;
        let mut c = self.config()?;
        self.check_engine(&c)?;
        let p = c
            .previous
            .clone()
            .context("No retained container available")?;
        let old = self
            .docker
            .inspect("container", &p.container_id)?
            .context("Retained container missing")?;
        self.check_network(&old)?;
        let original = p.source_volume.as_ref().unwrap_or(&c.volume);
        if validate_installation(&old)? != *original || old["Image"] != p.image_id {
            bail!("Retained container has a different volume");
        }
        let mut failed = None;
        if let Some(current) = self.docker.inspect("container", &c.container)? {
            if current["Id"] != old["Id"] {
                self.check_network(&current)?;
                if validate_installation(&current)? != c.volume {
                    bail!("Current container has a different volume; rollback refused before shutdown");
                }
                let image = self
                    .docker
                    .inspect("image", text(&current["Image"])?.as_str())?
                    .context("Current image missing")?;
                if p.source_volume.is_some() {
                    if original == &c.volume || !crate::migration::legacy(&old)? {
                        bail!("Cannot restore a migrated database in place");
                    }
                    validate_supported_runtime(&image)?;
                } else if !in_place(&p.compatibility, &compatibility(&image)?) {
                    bail!("Database compatibility is unproven; automatic rollback refused");
                }
                self.docker.run(&s(&["stop", "-t", "120", &c.container]))?;
                self.docker
                    .run(&s(&["update", "--restart", "no", &c.container]))?;
                let n = format!("{}-failed-{}", c.container, epoch());
                self.docker.run(&s(&["rename", &c.container, &n]))?;
                failed = Some(n);
            }
        }
        if old["Name"] != format!("/{}", c.container) {
            self.docker
                .run(&s(&["rename", &p.container_id, &c.container]))?;
        }
        if old["HostConfig"]["RestartPolicy"]["Name"] != p.restart_policy {
            self.docker.run(&s(&[
                "update",
                "--restart",
                &p.restart_policy,
                &p.container_id,
            ]))?;
        }
        if p.restore_stopped {
            c.desired_running = false;
        }
        if c.desired_running {
            self.docker.run(&s(&["start", &p.container_id]))?;
        }
        if let Some(original) = p.source_volume {
            c.volume = original;
        }
        c.image = p.image_id;
        c.previous = None;
        c.pending = None;
        self.store.save(&c)?;
        Ok(json!({"rolled_back":true,"failed_container_retained":failed,"data_preserved":true}))
    }
    /// Persist one observation without restarting or changing the runtime.
    ///
    /// # Errors
    /// Returns an error if the monitor record cannot be written durably.
    pub fn record_observation(&self) -> Result<()> {
        let report = self
            .status()
            .unwrap_or_else(|e| json!({"error":format!("{e:#}")}));
        self.remember_height(&report);
        crate::config::atomic_json(
            &self.store.root().join("monitor.json"),
            &json!({"checked_at":epoch(),"status":report}),
        )
    }
}

/// Return the current Unix timestamp, using zero if the clock predates the epoch.
pub fn epoch() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}
fn text(v: &Value) -> Result<String> {
    Ok(v.as_str()
        .map(str::to_string)
        .context("Required Docker metadata is missing")?)
}
pub(crate) fn environment(i: &Value) -> std::collections::BTreeMap<String, String> {
    i["Config"]["Env"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|v| v.as_str()?.split_once('='))
        .map(|(k, v)| (k.into(), v.into()))
        .collect()
}
pub(crate) fn compatibility(image: &Value) -> Result<Value> {
    let e = environment(image);
    Ok(
        json!({"zakura":e.get("ZAKURA_VERSION").context("Image is missing ZAKURA_VERSION")?,"database_major":e.get("ZAKURA_DB_MAJOR").context("Image is missing ZAKURA_DB_MAJOR")?,"ztreamer":e.get("ZTREAMER_VERSION").context("Image is missing ZTREAMER_VERSION")?}),
    )
}

fn contract(zakura: &str, database_major: &str, ztreamer: &str) -> Value {
    json!({"zakura": zakura, "database_major": database_major, "ztreamer": ztreamer})
}

fn supported_contract() -> Value {
    contract(
        SUPPORTED_ZAKURA_VERSION,
        SUPPORTED_DATABASE_MAJOR,
        SUPPORTED_ZTREAMER_VERSION,
    )
}

fn predecessor(declared: &Value) -> bool {
    IN_PLACE_PREDECESSORS
        .iter()
        .any(|&(zakura, major, ztreamer)| *declared == contract(zakura, major, ztreamer))
}

/// Whether `update` may replace runtime `from` with `to` on the same volume:
/// an identical contract, or a same-format predecessor moving to the supported
/// runtime. `rollback` reverses only such an update. Any database format change
/// needs the reviewed copy migration.
fn in_place(from: &Value, to: &Value) -> bool {
    from == to || (predecessor(from) && *to == supported_contract())
}

fn validate_supported_runtime(image: &Value) -> Result<()> {
    let declared = compatibility(image)?;
    let supported = supported_contract();
    if declared != supported {
        bail!("Unsupported runtime versions: {declared}; this CLI supports {supported}");
    }
    Ok(())
}

fn parse_wallet_limits(env: &std::collections::BTreeMap<String, String>) -> Result<WalletLimits> {
    fn configured(
        env: &std::collections::BTreeMap<String, String>,
        name: &str,
        fallback: u16,
    ) -> Result<u16> {
        let Some(raw) = env.get(name) else {
            return Ok(fallback);
        };
        let value: u16 = raw
            .parse()
            .with_context(|| format!("{name} must be an integer from 1 through 4096"))?;
        if !(1..=4096).contains(&value) {
            bail!("{name} must be an integer from 1 through 4096");
        }
        Ok(value)
    }
    let max_active_rpcs = configured(env, "ZOVEREIGN_MAX_ACTIVE_RPCS", 32)?;
    let max_block_scans = configured(env, "ZOVEREIGN_MAX_BLOCK_SCANS", 4)?;
    if max_block_scans >= max_active_rpcs {
        bail!("ZOVEREIGN_MAX_BLOCK_SCANS must be below ZOVEREIGN_MAX_ACTIVE_RPCS to leave room for other wallet requests");
    }
    Ok(WalletLimits {
        max_active_rpcs,
        max_block_scans,
    })
}

pub(crate) fn validate_installation(i: &Value) -> Result<String> {
    // Docker runs the entrypoint followed by the command, so the runtime may appear in either.
    let entry = i["Config"]["Entrypoint"]
        .as_array()
        .context("Container has no entrypoint")?;
    let cmd = i["Config"]["Cmd"]
        .as_array()
        .map(Vec::as_slice)
        .unwrap_or_default();
    if !entry
        .iter()
        .chain(cmd)
        .any(|x| x == "/opt/zovereign/stack.py")
    {
        bail!("Container is not the combined Zovereign runtime");
    }
    if !crate::migration::legacy(i)? && !predecessor(&compatibility(i)?) {
        validate_supported_runtime(i)?;
    }
    let e = environment(i);
    if e.get("DATA_DIR").map(String::as_str).unwrap_or("/data") != "/data" {
        bail!("Custom DATA_DIR is not supported by this CLI yet");
    }
    let mounts = i["Mounts"]
        .as_array()
        .context("Container has no data mount")?;
    let m = mounts
        .iter()
        .find(|m| m["Destination"] == "/data")
        .context("Container does not persist /data")?;
    if m["Type"] != "volume" || m["RW"] != true {
        bail!("CLI adoption currently requires a writable named volume at /data");
    }
    text(&m["Name"])
}

/// Recreate only settings we can faithfully express; reject other settings
/// before stopping the user's container. Preserve TLS mounts, ports and overrides.
pub(crate) fn recreate_args(
    i: &Value,
    old_image: &Value,
    new_image: &str,
    name: &str,
) -> Result<Vec<String>> {
    let h = &i["HostConfig"];
    for key in [
        "Privileged",
        "ReadonlyRootfs",
        "OomKillDisable",
        "PublishAllPorts",
        "AutoRemove",
        "Init",
    ] {
        if h[key] == true {
            bail!("Update cannot yet preserve HostConfig.{key}; use the documented manual update procedure");
        }
    }
    for key in [
        "CapAdd",
        "CapDrop",
        "Devices",
        "DeviceRequests",
        "SecurityOpt",
        "ExtraHosts",
        "Dns",
        "DnsSearch",
        "Binds",
        "Links",
        "VolumesFrom",
        "Tmpfs",
        "Ulimits",
        "PortSpecs",
        "GroupAdd",
        "DeviceCgroupRules",
        "Sysctls",
        "StorageOpt",
    ] {
        if !h[key].is_null() && h[key] != json!([]) && h[key] != json!({}) {
            bail!("Update cannot yet preserve HostConfig.{key}");
        }
    }
    for key in [
        "Memory",
        "MemorySwap",
        "MemoryReservation",
        "NanoCpus",
        "CpuShares",
        "CpuQuota",
        "CpuPeriod",
        "CpuRealtimePeriod",
        "CpuRealtimeRuntime",
        "BlkioWeight",
        "PidsLimit",
        "ShmSize",
    ] {
        let n = h[key].as_i64().unwrap_or(0);
        if n != 0 && !(key == "ShmSize" && n == 67108864) {
            bail!("Update cannot yet preserve resource setting {key}");
        }
    }
    for key in [
        "CpusetCpus",
        "CpusetMems",
        "PidMode",
        "UTSMode",
        "CgroupParent",
        "VolumeDriver",
    ] {
        if !h[key].as_str().unwrap_or("").is_empty() {
            bail!("Update cannot yet preserve HostConfig.{key}");
        }
    }
    if !["", "private"].contains(&h["IpcMode"].as_str().unwrap_or("")) {
        bail!("Custom IPC mode requires a manual update");
    }
    if !["", "runc"].contains(&h["Runtime"].as_str().unwrap_or("")) {
        bail!("Custom container runtime requires a manual update");
    }
    if i["Config"]["Tty"] == true || i["Config"]["OpenStdin"] == true {
        bail!("Interactive containers require a manual update");
    }
    let hostname = i["Config"]["Hostname"].as_str().unwrap_or("");
    if !hostname.is_empty() && !i["Id"].as_str().unwrap_or("").starts_with(hostname) {
        bail!("Custom hostname requires a manual update");
    }
    let net = h["NetworkMode"].as_str().unwrap_or("default");
    if !["default", "bridge"].contains(&net) {
        bail!("Update cannot yet preserve custom network '{net}'");
    }
    let mut args = s(&[
        "create",
        "--name",
        name,
        "--network",
        net,
        "--restart",
        h["RestartPolicy"]["Name"]
            .as_str()
            .unwrap_or("unless-stopped"),
        "--stop-timeout",
        &i["Config"]["StopTimeout"]
            .as_u64()
            .unwrap_or(120)
            .to_string(),
    ]);
    if h["RestartPolicy"]["MaximumRetryCount"]
        .as_u64()
        .unwrap_or(0)
        != 0
    {
        bail!("Custom restart retry count is not supported for managed updates");
    }
    for m in i["Mounts"].as_array().context("Missing mounts")? {
        let kind = text(&m["Type"])?;
        if !["volume", "bind"].contains(&kind.as_str()) {
            bail!("Unsupported mount type {kind}");
        }
        let src = if kind == "volume" {
            text(&m["Name"])?
        } else {
            text(&m["Source"])?
        };
        let dst = text(&m["Destination"])?;
        if src.contains(',') || dst.contains(',') {
            bail!("Mount paths containing commas require manual update");
        }
        let propagation = m["Propagation"].as_str().unwrap_or("");
        if !["", "rprivate"].contains(&propagation) {
            bail!("Custom mount propagation requires a manual update");
        }
        let mut mount = format!("type={kind},src={src},dst={dst}");
        if m["RW"] != true {
            mount.push_str(",readonly");
        }
        args.extend(s(&["--mount", &mount]));
    }
    if let Some(ports) = h["PortBindings"].as_object() {
        for (port, bindings) in ports {
            for b in bindings.as_array().context("Invalid port bindings")? {
                let ip = b["HostIp"].as_str().unwrap_or("");
                let ip = if ip.contains(':') {
                    format!("[{ip}]")
                } else {
                    ip.into()
                };
                args.extend(s(&[
                    "-p",
                    &format!("{ip}:{}:{port}", text(&b["HostPort"])?),
                ]));
            }
        }
    }
    let old_env = environment(old_image);
    for (k, v) in environment(i) {
        if old_env.get(&k) != Some(&v) {
            if ["ZAKURA_VERSION", "ZAKURA_DB_MAJOR", "ZTREAMER_VERSION"].contains(&k.as_str()) {
                bail!("Runtime version metadata was overridden");
            }
            args.extend(s(&["-e", &format!("{k}={v}")]));
        }
    }
    if let Some(labels) = i["Config"]["Labels"].as_object() {
        for (k, v) in labels {
            // New image provenance must come from the candidate image itself.
            if old_image["Config"]["Labels"].get(k) != Some(v) {
                args.extend(s(&[
                    "--label",
                    &format!("{k}={}", v.as_str().unwrap_or("")),
                ]));
            }
        }
    }
    if let Some(driver) = h["LogConfig"]["Type"].as_str() {
        if !driver.is_empty() {
            args.extend(s(&["--log-driver", driver]));
        }
    }
    if let Some(opts) = h["LogConfig"]["Config"].as_object() {
        for (k, v) in opts {
            args.extend(s(&["--log-opt", &format!("{k}={}", text(v)?)]));
        }
    }
    for (key, flag) in [
        ("User", "--user"),
        ("WorkingDir", "--workdir"),
        ("StopSignal", "--stop-signal"),
    ] {
        if let Some(v) = i["Config"][key].as_str() {
            if !v.is_empty() {
                args.extend(s(&[flag, v]));
            }
        }
    }
    if i["Config"]["Entrypoint"] != old_image["Config"]["Entrypoint"]
        || i["Config"]["Cmd"] != old_image["Config"]["Cmd"]
        || i["Config"]["Healthcheck"] != old_image["Config"]["Healthcheck"]
    {
        bail!("Custom entrypoint, command, or healthcheck requires a manual update");
    }
    args.push(new_image.into());
    Ok(args)
}

fn x86_cpuinfo_has_bmi2_and_adx(arch: &str, cpuinfo: &str) -> bool {
    if !matches!(arch, "x86_64" | "amd64") {
        return true;
    }
    let mut has_bmi2 = false;
    let mut has_adx = false;
    for token in cpuinfo.split_whitespace() {
        if token == "bmi2" {
            has_bmi2 = true;
        } else if token == "adx" {
            has_adx = true;
        }
        if has_bmi2 && has_adx {
            return true;
        }
    }
    false
}

fn local_volume_capacity_from(
    arch: &str,
    volume_info: &Value,
    cpuinfo: &str,
    query_space: impl FnOnce(&std::path::Path) -> Option<DiskSpace>,
) -> Option<Value> {
    if volume_info["Driver"].as_str() != Some("local") {
        return None;
    }
    if !volume_info["Options"].is_null() && volume_info["Options"] != json!({}) {
        return None;
    }
    let mountpoint = volume_info["Mountpoint"]
        .as_str()
        .filter(|path| path.starts_with('/'))?;
    let mount_path = std::path::Path::new(mountpoint);
    let mut entries = std::fs::read_dir(mount_path).ok()?;
    // Non-empty volumes must run `stack.check_volume` inside the container.
    if entries.next().is_some() {
        return None;
    }
    let space = query_space(mount_path)?;
    Some(json!({
        "free_bytes": space.free_bytes,
        "total_bytes": space.total_bytes,
        "cpu_compatible": x86_cpuinfo_has_bmi2_and_adx(arch, cpuinfo),
    }))
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct DiskSpace {
    free_bytes: u64,
    total_bytes: u64,
}

fn is_vm_backed_docker(operating_system: &str, kernel_version: &str) -> bool {
    let os_lower = operating_system.to_ascii_lowercase();
    let kernel_lower = kernel_version.to_ascii_lowercase();
    [
        "docker desktop",
        "orbstack",
        "colima",
        "lima",
        "rancher desktop",
    ]
    .iter()
    .any(|needle| os_lower.contains(needle))
        || kernel_lower.contains("linuxkit")
}

fn parse_df_posix_kib(output: &str) -> Option<DiskSpace> {
    let data_line = output.lines().nth(1)?;
    let tokens: Vec<&str> = data_line.split_whitespace().collect();
    // POSIX `df -Pk`: <fs> <1024-blocks> <used> <available> <capacity%> <mountpoint...>
    for (idx, token) in tokens.iter().enumerate() {
        if idx < 3 {
            continue;
        }
        let is_percent = token
            .strip_suffix('%')
            .is_some_and(|pct| !pct.is_empty() && pct.bytes().all(|b| b.is_ascii_digit()));
        if !is_percent {
            continue;
        }
        let (Ok(total_kib), Ok(_used_kib), Ok(free_kib)) = (
            tokens[idx - 3].parse::<u64>(),
            tokens[idx - 2].parse::<u64>(),
            tokens[idx - 1].parse::<u64>(),
        ) else {
            continue;
        };
        return Some(DiskSpace {
            free_bytes: free_kib.checked_mul(1024)?,
            total_bytes: total_kib.checked_mul(1024)?,
        });
    }
    None
}

fn query_path_disk_space(path: &std::path::Path) -> Option<DiskSpace> {
    let output = std::process::Command::new("df")
        .env("LC_ALL", "C")
        .env("LANG", "C")
        .args(["-Pk", "--"])
        .arg(path)
        .stdin(std::process::Stdio::null())
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    parse_df_posix_kib(&String::from_utf8(output.stdout).ok()?)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn image() -> Value {
        json!({"Config":{"Env":["ZAKURA_VERSION=1.11.0","ZAKURA_DB_MAJOR=35","ZTREAMER_VERSION=v0.4.5","DATA_DIR=/data"],"Entrypoint":["/usr/bin/tini","--","python3","/opt/zovereign/stack.py"],"Cmd":["run"]}})
    }
    fn container() -> Value {
        let mut i = image();
        i["Mounts"] = json!([{"Type":"volume","Name":"zovereign-data","Destination":"/data","RW":true},{"Type":"bind","Source":"/srv/tls","Destination":"/tls","RW":false}]);
        i["HostConfig"] = json!({"NetworkMode":"bridge","RestartPolicy":{"Name":"unless-stopped","MaximumRetryCount":0},"PortBindings":{"9067/tcp":[{"HostIp":"127.0.0.1","HostPort":"19067"}]},"LogConfig":{"Type":"json-file","Config":{"max-size":"20m"}}});
        i["Config"]["Env"].as_array_mut().unwrap().extend([
            json!("TLS_CERT=/tls/cert.pem"),
            json!("TLS_KEY=/tls/key.pem"),
            json!("DOWNLOAD_WORKERS=5"),
        ]);
        i
    }
    #[test]
    fn recreation_keeps_ports_tls_and_overrides() {
        let args = recreate_args(&container(), &image(), "sha256:new", "zovereign").unwrap();
        for expected in [
            "127.0.0.1:19067:9067/tcp",
            "type=volume,src=zovereign-data,dst=/data",
            "type=bind,src=/srv/tls,dst=/tls,readonly",
            "TLS_CERT=/tls/cert.pem",
            "TLS_KEY=/tls/key.pem",
            "DOWNLOAD_WORKERS=5",
        ] {
            assert!(args.contains(&expected.to_string()), "{expected}");
        }
        assert!(!args.contains(&"ZAKURA_DB_MAJOR=35".into()));
    }
    #[test]
    fn update_uses_new_image_provenance_and_keeps_user_labels() {
        let mut old = image();
        old["Config"]["Labels"] = json!({"org.opencontainers.image.revision":"old"});
        let mut i = container();
        i["Config"]["Labels"] =
            json!({"org.opencontainers.image.revision":"old","io.zovereign.managed":"1"});
        let args = recreate_args(&i, &old, "new", "zovereign").unwrap();
        assert!(!args.contains(&"org.opencontainers.image.revision=old".into()));
        assert!(args.contains(&"io.zovereign.managed=1".into()));
    }
    #[test]
    fn unpreserved_settings_are_refused_before_update() {
        let mut i = container();
        i["HostConfig"]["Privileged"] = json!(true);
        assert!(recreate_args(&i, &image(), "new", "zovereign").is_err());
        let mut i = container();
        i["HostConfig"]["Memory"] = json!(1024);
        assert!(recreate_args(&i, &image(), "new", "zovereign").is_err());
    }
    #[test]
    fn adoption_requires_combined_runtime_and_persistence() {
        assert_eq!(
            validate_installation(&container()).unwrap(),
            "zovereign-data"
        );
        let mut i = container();
        i["Config"]["Entrypoint"] = json!(["nginx"]);
        assert!(validate_installation(&i).is_err());
        // `docker run --entrypoint /usr/bin/tini IMAGE -- python3 /opt/zovereign/stack.py`
        let mut i = container();
        i["Config"]["Entrypoint"] = json!(["/usr/bin/tini"]);
        i["Config"]["Cmd"] = json!(["--", "python3", "/opt/zovereign/stack.py"]);
        assert_eq!(validate_installation(&i).unwrap(), "zovereign-data");
        i["Config"]["Cmd"] = json!(["--", "sleep", "infinity"]);
        assert!(validate_installation(&i).is_err());
        let mut i = container();
        i["Mounts"] = json!([]);
        assert!(validate_installation(&i).is_err());
    }
    #[test]
    fn runtime_versions_must_match_the_supported_contract() {
        assert!(validate_supported_runtime(&image()).is_ok());
        for (key, value) in [
            ("ZAKURA_VERSION", "2.0.0"),
            ("ZAKURA_DB_MAJOR", "31"),
            ("ZTREAMER_VERSION", "v99.0.0"),
            ("ZAKURA_VERSION", ""),
        ] {
            let mut unsupported = image();
            let env = unsupported["Config"]["Env"].as_array_mut().unwrap();
            for entry in env {
                if entry.as_str().unwrap().starts_with(&format!("{key}=")) {
                    *entry = json!(format!("{key}={value}"));
                }
            }
            assert!(
                validate_supported_runtime(&unsupported).is_err(),
                "unsupported {key}={value} must be rejected"
            );
        }
        assert!(validate_supported_runtime(&json!({})).is_err());
    }

    #[test]
    fn same_format_predecessor_updates_in_place_and_only_forward() {
        let older = contract("1.9.3", "35", "v0.4.3-nu8");
        let previous = contract("1.10.0", "35", "v0.4.4");
        let supported = supported_contract();
        for pred in [&older, &previous] {
            assert!(in_place(pred, &supported));
            assert!(in_place(pred, pred));
            assert!(!in_place(&supported, pred), "update never downgrades");
        }
        assert!(in_place(&supported, &supported));
        assert!(
            !in_place(&previous, &older),
            "update never downgrades between predecessors"
        );
        let legacy = contract("1.9.0", "32", "v0.2.0");
        assert!(
            !in_place(&legacy, &supported),
            "format 32 needs the copy migration"
        );
        assert!(!in_place(&previous, &contract("1.11.0", "36", "v0.4.5")));
        assert!(!in_place(&previous, &contract("1.11.0", "35", "v0.4.4")));
    }
    #[test]
    fn a_same_format_predecessor_installation_stays_manageable() {
        for (zakura, ztreamer) in [("1.9.3", "v0.4.3-nu8"), ("1.10.0", "v0.4.4")] {
            let mut i = container();
            for entry in i["Config"]["Env"].as_array_mut().unwrap() {
                match entry.as_str().unwrap() {
                    e if e.starts_with("ZAKURA_VERSION=") => {
                        *entry = json!(format!("ZAKURA_VERSION={zakura}"))
                    }
                    e if e.starts_with("ZTREAMER_VERSION=") => {
                        *entry = json!(format!("ZTREAMER_VERSION={ztreamer}"))
                    }
                    _ => {}
                }
            }
            assert_eq!(validate_installation(&i).unwrap(), "zovereign-data");
            assert!(
                validate_supported_runtime(&i).is_err(),
                "setup still requires the supported runtime"
            );
        }
    }

    #[test]
    fn wallet_limits_validate_defaults_overrides_and_bounds() {
        let empty = std::collections::BTreeMap::new();
        assert_eq!(
            parse_wallet_limits(&empty).unwrap(),
            WalletLimits {
                max_active_rpcs: 32,
                max_block_scans: 4
            }
        );
        let custom = std::collections::BTreeMap::from([
            ("ZOVEREIGN_MAX_ACTIVE_RPCS".into(), "64".into()),
            ("ZOVEREIGN_MAX_BLOCK_SCANS".into(), "8".into()),
        ]);
        assert_eq!(
            parse_wallet_limits(&custom).unwrap(),
            WalletLimits {
                max_active_rpcs: 64,
                max_block_scans: 8
            }
        );
        for (total, scans) in [("4", "4"), ("0", "1"), ("32", "0"), ("4097", "4")] {
            let bad = std::collections::BTreeMap::from([
                ("ZOVEREIGN_MAX_ACTIVE_RPCS".into(), total.into()),
                ("ZOVEREIGN_MAX_BLOCK_SCANS".into(), scans.into()),
            ]);
            assert!(
                parse_wallet_limits(&bad).is_err(),
                "limits ({total}, {scans}) must fail"
            );
        }
    }

    #[test]
    fn approved_versions_match_the_bundled_runtime() {
        let dockerfile = include_str!("../../../Dockerfile");
        for (key, value) in [
            ("ZAKURA_VERSION", SUPPORTED_ZAKURA_VERSION),
            ("ZAKURA_DB_MAJOR", SUPPORTED_DATABASE_MAJOR),
            ("ZTREAMER_VERSION", SUPPORTED_ZTREAMER_VERSION),
        ] {
            assert!(
                dockerfile.contains(&format!("{key}={value}")),
                "review the CLI compatibility policy when changing Dockerfile {key}"
            );
        }
    }

    #[test]
    fn parses_posix_df_kib_output_including_spaces_in_paths() {
        let standard = "\
Filesystem       1024-blocks      Used Available Capacity Mounted on
/dev/nvme0n1p4     966439704  13456789 903864320       2% /
";
        assert_eq!(
            parse_df_posix_kib(standard),
            Some(DiskSpace {
                free_bytes: 903_864_320 * 1024,
                total_bytes: 966_439_704 * 1024,
            })
        );

        let spaced = "\
Filesystem       1024-blocks      Used Available Capacity Mounted on
/dev/sda1          500000000 100000000 400000000      20% /mnt/docker data
";
        assert_eq!(
            parse_df_posix_kib(spaced),
            Some(DiskSpace {
                free_bytes: 400_000_000 * 1024,
                total_bytes: 500_000_000 * 1024,
            })
        );

        assert_eq!(parse_df_posix_kib("header only\n"), None);
        assert_eq!(parse_df_posix_kib("header\nnot valid output\n"), None);
    }

    #[test]
    fn detects_vm_backed_docker_engines() {
        assert!(is_vm_backed_docker("Docker Desktop", "7.0.14-linuxkit"));
        assert!(is_vm_backed_docker("Ubuntu 24.04", "6.6.0-linuxkit"));
        assert!(is_vm_backed_docker("OrbStack", "6.10.0"));
        assert!(is_vm_backed_docker("Colima", "6.8.0"));
        assert!(!is_vm_backed_docker(
            "Ubuntu 22.04.5 LTS",
            "5.15.0-112-generic"
        ));
    }

    #[test]
    fn local_volume_fast_path_checks_empty_mountpoint_and_x86_cpu_flags() {
        static COUNTER: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        struct TempDir(std::path::PathBuf);
        impl Drop for TempDir {
            fn drop(&mut self) {
                let _ = std::fs::remove_dir_all(&self.0);
            }
        }
        let seq = COUNTER.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        let dir = TempDir(std::env::temp_dir().join(format!(
            "zovereign-vol-fastpath-{}-{}-{seq}",
            std::process::id(),
            epoch()
        )));
        std::fs::create_dir_all(&dir.0).unwrap();
        let mount = dir.0.to_str().unwrap();
        let space = DiskSpace {
            free_bytes: 850 * 1024_u64.pow(3),
            total_bytes: 1024_u64.pow(4),
        };
        let vol = json!({"Name": "zovereign-data", "Driver": "local", "Mountpoint": mount, "Options": null});

        // Empty local volume on x86_64 with bmi2 + adx succeeds.
        let ok_x86 =
            local_volume_capacity_from("x86_64", &vol, "flags : fpu bmi2 avx2 adx\n", |_| {
                Some(space)
            })
            .unwrap();
        assert_eq!(ok_x86["free_bytes"], space.free_bytes);
        assert_eq!(ok_x86["total_bytes"], space.total_bytes);
        assert_eq!(ok_x86["cpu_compatible"], true);

        // Missing adx on x86_64 reports cpu_compatible = false without needing a container.
        let missing_adx =
            local_volume_capacity_from("x86_64", &vol, "flags : fpu bmi2 avx2\n", |_| Some(space))
                .unwrap();
        assert_eq!(missing_adx["cpu_compatible"], false);

        // ARM64 needs neither x86 flag.
        let ok_arm =
            local_volume_capacity_from("aarch64", &vol, "Features : fp asimd\n", |_| Some(space))
                .unwrap();
        assert_eq!(ok_arm["cpu_compatible"], true);

        // Custom volume drivers or options fall back to the container probe.
        let custom_driver = json!({"Name": "zovereign-data", "Driver": "nfs", "Mountpoint": mount, "Options": null});
        assert!(
            local_volume_capacity_from("x86_64", &custom_driver, "bmi2 adx", |_| Some(space))
                .is_none()
        );
        let custom_opts = json!({"Name": "zovereign-data", "Driver": "local", "Mountpoint": mount, "Options": {"type": "none"}});
        assert!(
            local_volume_capacity_from("x86_64", &custom_opts, "bmi2 adx", |_| Some(space))
                .is_none()
        );

        // A non-empty volume must return None so container-based `stack.check_volume` runs.
        std::fs::write(dir.0.join(".network.json"), r#"{"network":"mainnet"}"#).unwrap();
        assert!(local_volume_capacity_from("x86_64", &vol, "bmi2 adx", |_| Some(space)).is_none());
    }

    #[test]
    fn setup_with_preflight_validates_report_before_touching_docker() {
        static COUNTER: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        struct TempDir(std::path::PathBuf);
        impl Drop for TempDir {
            fn drop(&mut self) {
                let _ = std::fs::remove_dir_all(&self.0);
            }
        }
        let seq = COUNTER.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        let dir = TempDir(std::env::temp_dir().join(format!(
            "zovereign-preflight-check-{}-{}-{seq}",
            std::process::id(),
            epoch()
        )));
        std::fs::create_dir_all(&dir.0).unwrap();
        let manager = Manager::new(dir.0.clone(), Some("test-ctx".into())).unwrap();
        let options = SetupOptions {
            image: "candidate",
            source: ImageSource::Local,
            container: "zovereign",
            volume: "zovereign-data",
            grpc_port: 9067,
            p2p_port: 8233,
            download_workers: None,
        };

        let not_ready = manager
            .setup_with_preflight(
                &options,
                json!({"ready": false, "network": "mainnet", "engine_id": "vm-1", "issues": ["too few CPUs"]}),
            )
            .unwrap_err();
        assert!(
            not_ready.to_string().contains("Machine checks failed"),
            "{not_ready}"
        );

        let wrong_network = manager
            .setup_with_preflight(
                &options,
                json!({"ready": true, "network": "testnet", "engine_id": "vm-1", "issues": []}),
            )
            .unwrap_err();
        assert!(
            wrong_network
                .to_string()
                .contains("does not match this profile"),
            "{wrong_network}"
        );

        let missing_engine_id = manager
            .setup_with_preflight(
                &options,
                json!({"ready": true, "network": "mainnet", "issues": []}),
            )
            .unwrap_err();
        assert!(
            missing_engine_id
                .to_string()
                .contains("Required Docker metadata is missing"),
            "{missing_engine_id}"
        );
    }
}
