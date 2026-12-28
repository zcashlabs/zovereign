#![forbid(unsafe_code)]
//! Native validated tar stream extractor for Zovereign snapshot archives.
//!
//! Reads an uncompressed tar stream from stdin (typically piped from
//! `zstd --decompress --stdout`) and extracts regular files and directories
//! under `<allowed_prefix>/` into `<destination>`, enforcing:
//! - header checksum verification and complete stream/trailer draining,
//! - POSIX ustar, GNU `@LongLink`, GNU base-256 (`>8 GiB`), and PAX (`typeflag 'x'`)
//!   extended headers (`path`, `size`),
//! - strict relative path containment under `<allowed_prefix>/` (rejecting
//!   absolute paths, `..`, unexpected roots, links, and special files),
//! - deterministic permissions stripped of setuid/setgid/sticky bits, and
//! - slack-proportional `DISK_RESERVE_GIB` free-space checks via `df -Pk`.

use std::collections::HashSet;
use std::env;
use std::ffi::OsStr;
use std::fs::{self, DirBuilder, File, OpenOptions, Permissions};
use std::io::{self, BufRead, BufReader, ErrorKind, Read, Write};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::path::{Component, Path, PathBuf};
use std::process::{self, Command};

const VERSION: &str = "0.1.0";
const TAR_BLOCK_BYTES: usize = 512;
const IO_BUFFER_BYTES: usize = 4 * 1024 * 1024;
const DISK_PROBE_INTERVAL_BYTES: u64 = 256 * 1024 * 1024;
const MAX_EXTENDED_HEADER_BYTES: u64 = 1024 * 1024;
const INSUFFICIENT_DISK_MESSAGE: &str =
    "Insufficient free disk to extract snapshot; downloaded archive retained";

fn main() {
    if let Err(message) = run() {
        let _ = writeln!(io::stderr(), "{message}");
        process::exit(1);
    }
}

fn run() -> Result<(), String> {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.len() == 1 && args[0] == "--version" {
        println!("zovereign-extract {VERSION}");
        return Ok(());
    }
    if args.len() != 3 {
        return Err(
            "Usage: zovereign-extract <destination> <allowed_prefix> <reserve_bytes>".into(),
        );
    }

    let destination = PathBuf::from(&args[0]);
    let allowed_prefix = &args[1];
    let reserve_bytes: u64 = args[2]
        .parse()
        .map_err(|_| format!("Invalid reserve_bytes value: {}", args[2]))?;

    if allowed_prefix.is_empty()
        || allowed_prefix == "."
        || allowed_prefix == ".."
        || allowed_prefix.contains('/')
        || allowed_prefix.contains('\0')
    {
        return Err(format!("Invalid allowed archive prefix: {allowed_prefix}"));
    }

    let dest_meta = fs::symlink_metadata(&destination).map_err(|err| {
        format!(
            "Failed to inspect extraction destination {}: {err}",
            destination.display()
        )
    })?;
    if !dest_meta.file_type().is_dir() {
        return Err(format!(
            "Extraction destination must be a real directory: {}",
            destination.display()
        ));
    }

    let mut verified_dirs = HashSet::new();
    verified_dirs.insert(destination.clone());
    let mut disk = DiskGuard::new(destination.clone(), reserve_bytes)?;

    let stdin = io::stdin();
    let mut reader = BufReader::with_capacity(IO_BUFFER_BYTES, stdin.lock());
    extract_tar_stream(
        &mut reader,
        &destination,
        allowed_prefix,
        &mut verified_dirs,
        &mut disk,
    )
}

type FreeSpaceProbe = fn(&Path) -> Result<u64, String>;

struct DiskGuard<P = FreeSpaceProbe> {
    destination: PathBuf,
    reserve_bytes: u64,
    cached_free: u64,
    bytes_since_probe: u64,
    probe: P,
}

impl DiskGuard<FreeSpaceProbe> {
    fn new(destination: PathBuf, reserve_bytes: u64) -> Result<Self, String> {
        Self::with_probe(destination, reserve_bytes, available_disk_bytes)
    }
}

impl<P: FnMut(&Path) -> Result<u64, String>> DiskGuard<P> {
    fn with_probe(destination: PathBuf, reserve_bytes: u64, mut probe: P) -> Result<Self, String> {
        let cached_free = probe(&destination)?;
        Ok(Self {
            destination,
            reserve_bytes,
            cached_free,
            bytes_since_probe: 0,
            probe,
        })
    }

    fn probe_interval(slack: u64) -> u64 {
        (slack / 2).max(DISK_PROBE_INTERVAL_BYTES)
    }

    fn needs_probe_for_required(&self, required: u64) -> bool {
        match self.cached_free.checked_sub(required) {
            Some(slack) => self.bytes_since_probe >= Self::probe_interval(slack),
            None => true,
        }
    }

    fn ensure_capacity(&mut self, remaining_file_bytes: u64) -> Result<(), String> {
        let required = remaining_file_bytes
            .checked_add(self.reserve_bytes)
            .ok_or_else(|| String::from(INSUFFICIENT_DISK_MESSAGE))?;
        if self.needs_probe_for_required(required) {
            self.cached_free = (self.probe)(&self.destination)?;
            self.bytes_since_probe = 0;
        }
        if self.cached_free < required {
            return Err(String::from(INSUFFICIENT_DISK_MESSAGE));
        }
        Ok(())
    }

    fn record_written(&mut self, written: u64, remaining_file_bytes: u64) -> Result<(), String> {
        self.cached_free = self.cached_free.saturating_sub(written);
        self.bytes_since_probe = self.bytes_since_probe.saturating_add(written);
        if remaining_file_bytes > 0 {
            let needs_check = match remaining_file_bytes.checked_add(self.reserve_bytes) {
                Some(required) => self.needs_probe_for_required(required),
                None => true,
            };
            if needs_check {
                self.ensure_capacity(remaining_file_bytes)?;
            }
        }
        Ok(())
    }
}

fn available_disk_bytes(path: &Path) -> Result<u64, String> {
    let output = Command::new("df")
        .env("LC_ALL", "C")
        .env("LANG", "C")
        .arg("-Pk")
        .arg("--")
        .arg(path)
        .output()
        .map_err(|err| format!("Failed to invoke df -Pk: {err}"))?;
    if !output.status.success() {
        return Err(format!(
            "df -Pk failed for {} with status {}",
            path.display(),
            output.status
        ));
    }
    let text = String::from_utf8_lossy(&output.stdout);
    parse_df_posix_free_bytes(&text)
        .ok_or_else(|| format!("Failed to parse df -Pk output for {}", path.display()))
}

fn parse_df_posix_free_bytes(output: &str) -> Option<u64> {
    let data_line = output.lines().nth(1)?;
    let tokens: Vec<&str> = data_line.split_whitespace().collect();
    // POSIX `df -Pk`: <fs> <1024-blocks> <used> <available> <capacity%> <mountpoint...>
    for (idx, token) in tokens.iter().enumerate() {
        if idx < 4 {
            continue;
        }
        let is_percent = *token == "-"
            || token
                .strip_suffix('%')
                .is_some_and(|pct| !pct.is_empty() && pct.bytes().all(|b| b.is_ascii_digit()));
        if !is_percent {
            continue;
        }
        let (Ok(_total_kib), Ok(_used_kib), Ok(free_kib)) = (
            tokens[idx - 3].parse::<u64>(),
            tokens[idx - 2].parse::<u64>(),
            tokens[idx - 1].parse::<u64>(),
        ) else {
            continue;
        };
        return free_kib.checked_mul(1024);
    }
    None
}

#[derive(Default)]
struct PaxOverrides {
    path: Option<String>,
    size: Option<u64>,
}

fn extract_tar_stream<R: BufRead, P: FnMut(&Path) -> Result<u64, String>>(
    reader: &mut R,
    destination: &Path,
    allowed_prefix: &str,
    verified_dirs: &mut HashSet<PathBuf>,
    disk: &mut DiskGuard<P>,
) -> Result<(), String> {
    let mut header = [0u8; TAR_BLOCK_BYTES];
    let mut pending_pax: Option<PaxOverrides> = None;
    let mut pending_gnu_path: Option<String> = None;

    loop {
        if !read_block_or_eof(reader, &mut header)? {
            return Err("Truncated tar archive: missing end-of-archive marker".into());
        }
        if is_zero_block(&header) {
            if pending_pax.is_some() || pending_gnu_path.is_some() {
                return Err("Dangling tar extended header without target entry".into());
            }
            let mut second = [0u8; TAR_BLOCK_BYTES];
            if !read_block_or_eof(reader, &mut second)? || !is_zero_block(&second) {
                return Err("Truncated tar archive: incomplete end-of-archive marker".into());
            }
            // Drain trailing block-factor padding so upstream zstd validates its frame checksum.
            drain_to_eof(reader)?;
            return Ok(());
        }

        verify_checksum(&header)?;
        let typeflag = header[156];
        let header_size = parse_size(&header[124..136])?;

        match typeflag {
            b'x' => {
                if pending_pax.is_some() {
                    return Err("Duplicate PAX extended header without target entry".into());
                }
                let payload = read_metadata_payload(reader, header_size, "PAX extended header")?;
                pending_pax = Some(parse_pax_records(&payload, false)?);
                continue;
            }
            b'g' => {
                let payload =
                    read_metadata_payload(reader, header_size, "PAX global extended header")?;
                let _ = parse_pax_records(&payload, true)?;
                continue;
            }
            b'L' => {
                if pending_gnu_path.is_some() {
                    return Err("Duplicate GNU LongLink header without target entry".into());
                }
                let payload = read_metadata_payload(reader, header_size, "GNU LongLink header")?;
                let trimmed = strip_trailing_nuls(&payload);
                if trimmed.is_empty() || trimmed.contains(&0) {
                    return Err("Invalid GNU LongLink path".into());
                }
                let path = std::str::from_utf8(trimmed)
                    .map_err(|_| String::from("GNU LongLink path is not valid UTF-8"))?;
                pending_gnu_path = Some(path.to_string());
                continue;
            }
            b'K' => {
                return Err("Links and special files are not allowed: GNU LongLink target".into());
            }
            b'S' => {
                return Err("Sparse tar entries are not supported".into());
            }
            _ => {}
        }

        let pax = pending_pax.take().unwrap_or_default();
        let gnu_path = pending_gnu_path.take();
        let raw_path = if let Some(path) = pax.path {
            path
        } else if let Some(path) = gnu_path {
            path
        } else {
            parse_ustar_path(&header)?
        };
        let entry_size = pax.size.unwrap_or(header_size);

        let is_dir = match typeflag {
            b'5' => true,
            b'0' | 0 => raw_path.ends_with('/'),
            _ => {
                return Err(format!(
                    "Links and special files are not allowed: {raw_path}"
                ));
            }
        };

        if header[157] != 0 {
            return Err(format!(
                "Links and special files are not allowed: {raw_path}"
            ));
        }

        let Some(relative_path) = validate_entry_path(&raw_path, allowed_prefix, is_dir)? else {
            if entry_size != 0 {
                return Err("Directory entry cannot have nonzero size".into());
            }
            continue;
        };

        let target_path = destination.join(&relative_path);
        if is_dir {
            if entry_size != 0 {
                return Err(format!(
                    "Directory entry cannot have nonzero size: {raw_path}"
                ));
            }
            ensure_safe_dir(&target_path, destination, verified_dirs)?;
            continue;
        }

        disk.ensure_capacity(entry_size)?;
        if let Some(parent) = target_path.parent() {
            ensure_safe_dir(parent, destination, verified_dirs)?;
        }
        let mut output = open_safe_output_file(&target_path)?;
        stream_entry_payload(reader, &mut output, entry_size, disk)?;
    }
}

fn is_zero_block(block: &[u8; TAR_BLOCK_BYTES]) -> bool {
    block.iter().all(|&b| b == 0)
}

fn read_block_or_eof<R: Read>(
    reader: &mut R,
    block: &mut [u8; TAR_BLOCK_BYTES],
) -> Result<bool, String> {
    let mut offset = 0usize;
    while offset < TAR_BLOCK_BYTES {
        match reader.read(&mut block[offset..]) {
            Ok(0) => {
                if offset == 0 {
                    return Ok(false);
                }
                return Err("Truncated tar header".into());
            }
            Ok(count) => offset += count,
            Err(err) if err.kind() == ErrorKind::Interrupted => continue,
            Err(err) => return Err(format!("Failed reading tar stream: {err}")),
        }
    }
    Ok(true)
}

fn read_exact_bytes<R: Read>(reader: &mut R, mut buf: &mut [u8]) -> Result<(), String> {
    while !buf.is_empty() {
        match reader.read(buf) {
            Ok(0) => return Err("Unexpected end of tar stream".into()),
            Ok(count) => buf = &mut buf[count..],
            Err(err) if err.kind() == ErrorKind::Interrupted => continue,
            Err(err) => return Err(format!("Failed reading tar stream: {err}")),
        }
    }
    Ok(())
}

fn discard_exact<R: BufRead>(reader: &mut R, mut count: u64) -> Result<(), String> {
    while count > 0 {
        let available = match reader.fill_buf() {
            Ok(buf) => buf,
            Err(err) if err.kind() == ErrorKind::Interrupted => continue,
            Err(err) => return Err(format!("Failed reading tar stream: {err}")),
        };
        if available.is_empty() {
            return Err("Unexpected end of tar stream".into());
        }
        let take = (available.len() as u64).min(count) as usize;
        reader.consume(take);
        count -= take as u64;
    }
    Ok(())
}

fn drain_to_eof<R: BufRead>(reader: &mut R) -> Result<(), String> {
    loop {
        let len = match reader.fill_buf() {
            Ok(buf) => buf.len(),
            Err(err) if err.kind() == ErrorKind::Interrupted => continue,
            Err(err) => return Err(format!("Failed draining tar trailer: {err}")),
        };
        if len == 0 {
            return Ok(());
        }
        reader.consume(len);
    }
}

fn tar_padding(size: u64) -> u64 {
    let rem = size % (TAR_BLOCK_BYTES as u64);
    if rem == 0 {
        0
    } else {
        (TAR_BLOCK_BYTES as u64) - rem
    }
}

fn read_metadata_payload<R: BufRead>(
    reader: &mut R,
    size: u64,
    kind: &str,
) -> Result<Vec<u8>, String> {
    if size > MAX_EXTENDED_HEADER_BYTES {
        return Err(format!(
            "{kind} exceeds maximum allowed size ({size} bytes)"
        ));
    }
    let mut payload = vec![0u8; size as usize];
    read_exact_bytes(reader, &mut payload)?;
    discard_exact(reader, tar_padding(size))?;
    Ok(payload)
}

fn strip_trailing_nuls(bytes: &[u8]) -> &[u8] {
    let mut end = bytes.len();
    while end > 0 && bytes[end - 1] == 0 {
        end -= 1;
    }
    &bytes[..end]
}

fn verify_checksum(block: &[u8; TAR_BLOCK_BYTES]) -> Result<(), String> {
    let raw = &block[148..156];
    let end = raw.iter().position(|&b| b == 0).unwrap_or(raw.len());
    let trimmed = std::str::from_utf8(&raw[..end])
        .map_err(|_| String::from("Invalid tar header checksum"))?
        .trim_matches(' ');
    if trimmed.is_empty() || !trimmed.bytes().all(|b| (b'0'..=b'7').contains(&b)) {
        return Err("Invalid tar header checksum".into());
    }
    let stored =
        u32::from_str_radix(trimmed, 8).map_err(|_| String::from("Invalid tar header checksum"))?;

    let unsigned_sum: u32 = block[..148].iter().map(|&b| u32::from(b)).sum::<u32>()
        + 8 * u32::from(b' ')
        + block[156..].iter().map(|&b| u32::from(b)).sum::<u32>();
    let signed_sum: i32 = block[..148]
        .iter()
        .map(|&b| i32::from(b as i8))
        .sum::<i32>()
        + 8 * i32::from(b' ' as i8)
        + block[156..]
            .iter()
            .map(|&b| i32::from(b as i8))
            .sum::<i32>();

    if stored == unsigned_sum || (signed_sum >= 0 && stored == signed_sum as u32) {
        Ok(())
    } else {
        Err("Invalid tar header checksum".into())
    }
}

fn parse_size(field: &[u8]) -> Result<u64, String> {
    if field.len() != 12 {
        return Err("Invalid tar size field width".into());
    }
    if field[0] & 0x80 != 0 {
        if field[0] & 0x40 != 0 {
            return Err("Negative tar entry size".into());
        }
        if (field[0] & 0x7f) != 0 || field[1] != 0 || field[2] != 0 || field[3] != 0 {
            return Err("Tar entry size overflows u64".into());
        }
        return Ok(u64::from_be_bytes([
            field[4], field[5], field[6], field[7], field[8], field[9], field[10], field[11],
        ]));
    }
    let end = field.iter().position(|&b| b == 0).unwrap_or(field.len());
    let trimmed = std::str::from_utf8(&field[..end])
        .map_err(|_| String::from("Invalid tar octal size"))?
        .trim_matches(' ');
    if trimmed.is_empty() {
        return Ok(0);
    }
    if !trimmed.bytes().all(|b| (b'0'..=b'7').contains(&b)) {
        return Err("Invalid tar octal size".into());
    }
    u64::from_str_radix(trimmed, 8).map_err(|_| String::from("Invalid tar octal size"))
}

fn parse_ustar_path(block: &[u8; TAR_BLOCK_BYTES]) -> Result<String, String> {
    let name_raw = &block[0..100];
    let name_end = name_raw
        .iter()
        .position(|&b| b == 0)
        .unwrap_or(name_raw.len());
    let name = std::str::from_utf8(&name_raw[..name_end])
        .map_err(|_| String::from("Tar entry path is not valid UTF-8"))?;

    if &block[257..263] == b"ustar\0" {
        let prefix_raw = &block[345..500];
        let prefix_end = prefix_raw
            .iter()
            .position(|&b| b == 0)
            .unwrap_or(prefix_raw.len());
        if prefix_end > 0 {
            let prefix = std::str::from_utf8(&prefix_raw[..prefix_end])
                .map_err(|_| String::from("Tar ustar prefix is not valid UTF-8"))?;
            return Ok(format!("{prefix}/{name}"));
        }
    }
    Ok(name.to_string())
}

fn parse_pax_records(payload: &[u8], is_global: bool) -> Result<PaxOverrides, String> {
    let mut overrides = PaxOverrides::default();
    let mut pos = 0usize;
    while pos < payload.len() {
        let rest = &payload[pos..];
        let Some(space_rel) = rest.iter().position(|&b| b == b' ') else {
            return Err("Invalid PAX extended header: missing length delimiter".into());
        };
        let len_bytes = &rest[..space_rel];
        if len_bytes.is_empty() || !len_bytes.iter().all(|b| b.is_ascii_digit()) {
            return Err("Invalid PAX extended header: non-numeric record length".into());
        }
        let rec_len: usize = std::str::from_utf8(len_bytes)
            .map_err(|_| String::from("Invalid PAX record length"))?
            .parse()
            .map_err(|_| String::from("PAX record length overflows usize"))?;
        if rec_len <= space_rel + 2 || pos + rec_len > payload.len() {
            return Err("Invalid PAX extended header: record length out of bounds".into());
        }
        if payload[pos + rec_len - 1] != b'\n' {
            return Err("Invalid PAX extended header: missing trailing newline".into());
        }
        let kv = &payload[pos + space_rel + 1..pos + rec_len - 1];
        let Some(eq_idx) = kv.iter().position(|&b| b == b'=') else {
            return Err("Invalid PAX extended header: missing '=' separator".into());
        };
        let key = &kv[..eq_idx];
        let val = &kv[eq_idx + 1..];
        pos += rec_len;

        if key == b"linkpath" {
            return Err("Links and special files are not allowed: PAX linkpath".into());
        }
        if key.starts_with(b"GNU.sparse.") || key.starts_with(b"SCHILY.sparse") {
            return Err("Sparse tar entries are not supported".into());
        }
        if key == b"path" {
            if is_global {
                return Err("Global PAX header cannot override entry path".into());
            }
            if val.is_empty() || val.contains(&0) {
                return Err("Invalid PAX path value".into());
            }
            let text = std::str::from_utf8(val)
                .map_err(|_| String::from("PAX path value is not valid UTF-8"))?;
            overrides.path = Some(text.to_string());
        } else if key == b"size" {
            if is_global {
                return Err("Global PAX header cannot override entry size".into());
            }
            let text = std::str::from_utf8(val)
                .map_err(|_| String::from("PAX size value is not valid UTF-8"))?;
            if text.is_empty() || !text.bytes().all(|b| b.is_ascii_digit()) {
                return Err("Invalid PAX size value".into());
            }
            let parsed: u64 = text
                .parse()
                .map_err(|_| String::from("PAX size overflows u64"))?;
            overrides.size = Some(parsed);
        }
    }
    Ok(overrides)
}

fn validate_entry_path(
    raw_path: &str,
    allowed_prefix: &str,
    is_dir: bool,
) -> Result<Option<PathBuf>, String> {
    if raw_path.is_empty() || raw_path.starts_with('/') || raw_path.contains('\0') {
        return Err(format!("Unexpected archive path: {raw_path}"));
    }
    let mut parts: Vec<&OsStr> = Vec::new();
    for component in Path::new(raw_path).components() {
        match component {
            Component::Normal(part) => parts.push(part),
            Component::CurDir => {}
            Component::ParentDir | Component::RootDir | Component::Prefix(_) => {
                return Err(format!("Unexpected archive path: {raw_path}"));
            }
        }
    }
    if parts.is_empty() {
        if is_dir {
            return Ok(None);
        }
        return Err(format!("Unexpected archive path: {raw_path}"));
    }
    if parts[0] != OsStr::new(allowed_prefix) {
        return Err(format!("Unexpected archive path: {raw_path}"));
    }
    let mut normalized = PathBuf::new();
    for part in parts {
        normalized.push(part);
    }
    Ok(Some(normalized))
}

fn ensure_safe_dir(
    dir: &Path,
    root: &Path,
    verified_dirs: &mut HashSet<PathBuf>,
) -> Result<(), String> {
    if verified_dirs.contains(dir) {
        return Ok(());
    }
    if dir != root {
        if let Some(parent) = dir.parent() {
            ensure_safe_dir(parent, root, verified_dirs)?;
        }
    }
    match fs::symlink_metadata(dir) {
        Ok(meta) if meta.file_type().is_dir() => {}
        Ok(_) => {
            return Err(format!(
                "Refusing non-directory path component: {}",
                dir.display()
            ));
        }
        Err(err) if err.kind() == ErrorKind::NotFound => {
            DirBuilder::new()
                .mode(0o755)
                .create(dir)
                .map_err(|create_err| {
                    format!("Failed creating directory {}: {create_err}", dir.display())
                })?;
        }
        Err(err) => {
            return Err(format!("Failed inspecting {}: {err}", dir.display()));
        }
    }
    verified_dirs.insert(dir.to_path_buf());
    Ok(())
}

fn open_safe_output_file(target: &Path) -> Result<File, String> {
    match fs::symlink_metadata(target) {
        Err(err) if err.kind() == ErrorKind::NotFound => OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o644)
            .open(target)
            .map_err(|open_err| format!("Failed creating {}: {open_err}", target.display())),
        Ok(meta) if meta.file_type().is_file() => {
            let file = OpenOptions::new()
                .write(true)
                .truncate(true)
                .open(target)
                .map_err(|open_err| format!("Failed opening {}: {open_err}", target.display()))?;
            fs::set_permissions(target, Permissions::from_mode(0o644)).map_err(|perm_err| {
                format!(
                    "Failed setting permissions on {}: {perm_err}",
                    target.display()
                )
            })?;
            Ok(file)
        }
        Ok(_) => Err(format!(
            "Refusing to overwrite non-regular file: {}",
            target.display()
        )),
        Err(err) => Err(format!("Failed inspecting {}: {err}", target.display())),
    }
}

fn stream_entry_payload<R: BufRead, P: FnMut(&Path) -> Result<u64, String>>(
    reader: &mut R,
    output: &mut File,
    entry_size: u64,
    disk: &mut DiskGuard<P>,
) -> Result<(), String> {
    let mut remaining = entry_size;
    while remaining > 0 {
        let available = match reader.fill_buf() {
            Ok(buf) => buf,
            Err(err) if err.kind() == ErrorKind::Interrupted => continue,
            Err(err) => return Err(format!("Failed reading tar file payload: {err}")),
        };
        if available.is_empty() {
            return Err("Unexpected end of tar stream while reading file payload".into());
        }
        let take = (available.len() as u64).min(remaining) as usize;
        output
            .write_all(&available[..take])
            .map_err(|err| format!("Failed writing extracted file payload: {err}"))?;
        reader.consume(take);
        remaining -= take as u64;
        disk.record_written(take as u64, remaining)?;
    }
    discard_exact(reader, tar_padding(entry_size))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::{Cell, RefCell};
    use std::rc::Rc;

    const MIB: u64 = 1024 * 1024;
    const GIB: u64 = 1024 * MIB;

    #[test]
    fn ample_slack_extraction_reduces_probes_well_below_fixed_interval() {
        let actual_free = Rc::new(Cell::new(650 * GIB));
        let probes = Rc::new(Cell::new(0usize));

        let probe_free = Rc::clone(&actual_free);
        let probe_count = Rc::clone(&probes);
        let mut guard = DiskGuard::with_probe(PathBuf::from("/data"), 20 * GIB, move |_| {
            probe_count.set(probe_count.get() + 1);
            Ok(probe_free.get())
        })
        .expect("initial disk probe should succeed");

        // Simulate extracting 270 GiB across 270 x 1 GiB files in 4 MiB chunks.
        let file_size = GIB;
        let chunk_size = IO_BUFFER_BYTES as u64;
        for _ in 0..270 {
            guard
                .ensure_capacity(file_size)
                .expect("capacity should be available");
            let mut remaining = file_size;
            while remaining > 0 {
                let written = remaining.min(chunk_size);
                actual_free.set(actual_free.get().saturating_sub(written));
                remaining -= written;
                guard
                    .record_written(written, remaining)
                    .expect("mid-file disk check should succeed");
            }
        }

        assert!(
            probes.get() >= 1 && probes.get() < 15,
            "expected < 15 probes across 270 GiB with 650 GiB free, got {}",
            probes.get()
        );
        assert_eq!(actual_free.get(), 380 * GIB);
    }

    #[test]
    fn single_large_file_with_ample_slack_uses_few_probes() {
        let actual_free = Rc::new(Cell::new(650 * GIB));
        let probes = Rc::new(Cell::new(0usize));

        let probe_free = Rc::clone(&actual_free);
        let probe_count = Rc::clone(&probes);
        let mut guard = DiskGuard::with_probe(PathBuf::from("/data"), 20 * GIB, move |_| {
            probe_count.set(probe_count.get() + 1);
            Ok(probe_free.get())
        })
        .expect("initial disk probe should succeed");

        let total_size = 270 * GIB;
        let chunk_size = IO_BUFFER_BYTES as u64;
        guard
            .ensure_capacity(total_size)
            .expect("capacity should be available");
        let mut remaining = total_size;
        while remaining > 0 {
            let written = remaining.min(chunk_size);
            actual_free.set(actual_free.get().saturating_sub(written));
            remaining -= written;
            guard
                .record_written(written, remaining)
                .expect("mid-file disk check should succeed");
        }

        assert!(
            probes.get() >= 1 && probes.get() < 15,
            "expected < 15 probes for a single 270 GiB file, got {}",
            probes.get()
        );
    }

    #[test]
    fn dynamic_external_disk_pressure_tightens_probes_and_aborts_mid_stream() {
        let reserve = 20 * GIB;
        let file_size = 120 * GIB;
        let actual_free = Rc::new(Cell::new(160 * GIB));
        let total_written = Rc::new(Cell::new(0u64));
        let probe_offsets = Rc::new(RefCell::new(Vec::<u64>::new()));

        // External writer drains additional disk space right before each subsequent probe,
        // driving slack from 20 GiB -> 8 GiB -> 4 GiB -> 1 GiB -> 256 MiB -> below reserve.
        let external_drain_schedule: [u64; 5] = [12 * GIB, 4 * GIB, 3 * GIB, 768 * MIB, 512 * MIB];
        let drain_index = Rc::new(Cell::new(0usize));

        let probe_free = Rc::clone(&actual_free);
        let probe_written = Rc::clone(&total_written);
        let probe_log = Rc::clone(&probe_offsets);
        let probe_drain_idx = Rc::clone(&drain_index);

        let mut guard = DiskGuard::with_probe(PathBuf::from("/data"), reserve, move |_| {
            let written_so_far = probe_written.get();
            probe_log.borrow_mut().push(written_so_far);
            if written_so_far > 0 {
                let idx = probe_drain_idx.get();
                if let Some(&drain) = external_drain_schedule.get(idx) {
                    probe_free.set(probe_free.get().saturating_sub(drain));
                    probe_drain_idx.set(idx + 1);
                }
            }
            Ok(probe_free.get())
        })
        .expect("initial disk probe should succeed");

        guard
            .ensure_capacity(file_size)
            .expect("initial file capacity should be available");

        let chunk_size = IO_BUFFER_BYTES as u64;
        let mut remaining = file_size;
        let mut abort_err = None;
        while remaining > 0 {
            let written = remaining.min(chunk_size);
            actual_free.set(actual_free.get().saturating_sub(written));
            total_written.set(total_written.get() + written);
            remaining -= written;
            if let Err(err) = guard.record_written(written, remaining) {
                abort_err = Some(err);
                break;
            }
        }

        assert_eq!(
            abort_err.as_deref(),
            Some(INSUFFICIENT_DISK_MESSAGE),
            "expected mid-stream abort once free space drops below remaining + reserve"
        );
        assert!(
            remaining > 0,
            "extraction must abort before completing the file"
        );

        let offsets = probe_offsets.borrow();
        let deltas: Vec<u64> = offsets.windows(2).map(|w| w[1] - w[0]).collect();
        assert_eq!(
            deltas,
            vec![
                10 * GIB,
                4 * GIB,
                2 * GIB,
                512 * MIB,
                DISK_PROBE_INTERVAL_BYTES,
            ],
            "probe intervals should tighten proportionally to slack and floor at DISK_PROBE_INTERVAL_BYTES"
        );
    }

    #[test]
    fn low_cached_free_triggers_immediate_reprobe_and_aborts_when_insufficient() {
        let actual_free = Rc::new(Cell::new(30 * GIB));
        let probes = Rc::new(Cell::new(0usize));

        let probe_free = Rc::clone(&actual_free);
        let probe_count = Rc::clone(&probes);
        let mut guard = DiskGuard::with_probe(PathBuf::from("/data"), 20 * GIB, move |_| {
            probe_count.set(probe_count.get() + 1);
            Ok(probe_free.get())
        })
        .expect("initial disk probe should succeed");

        // Requesting a file larger than cached slack (10 GiB) forces a re-probe immediately.
        let err = guard
            .ensure_capacity(11 * GIB)
            .expect_err("file exceeding free - reserve must fail");
        assert_eq!(err, INSUFFICIENT_DISK_MESSAGE);
        assert_eq!(probes.get(), 2);
    }

    #[test]
    fn required_bytes_overflow_returns_insufficient_disk_message() {
        let probes = Rc::new(Cell::new(0usize));
        let probe_count = Rc::clone(&probes);
        let mut guard = DiskGuard::with_probe(PathBuf::from("/data"), 20 * GIB, move |_| {
            probe_count.set(probe_count.get() + 1);
            Ok(u64::MAX)
        })
        .expect("initial disk probe should succeed");

        let err = guard
            .ensure_capacity(u64::MAX - 10 * GIB)
            .expect_err("overflowing remaining + reserve must fail in ensure_capacity");
        assert_eq!(err, INSUFFICIENT_DISK_MESSAGE);
        assert_eq!(
            probes.get(),
            1,
            "overflow check must fail before invoking an extra disk probe"
        );

        let err = guard
            .record_written(0, u64::MAX - 10 * GIB)
            .expect_err("overflowing remaining + reserve must fail in record_written");
        assert_eq!(err, INSUFFICIENT_DISK_MESSAGE);
        assert_eq!(probes.get(), 1);
    }
}
