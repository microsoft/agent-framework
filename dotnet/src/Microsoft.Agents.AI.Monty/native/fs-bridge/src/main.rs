// Copyright (c) Microsoft. All rights reserved.

use std::{
    collections::BTreeSet,
    io::{self, Read, Write},
    path::{Component, Path, PathBuf},
};

use anyhow::{Context, Result, bail};
use base64::{Engine as _, engine::general_purpose::STANDARD as BASE64};
#[cfg(unix)]
use cap_std::fs::{Dir, MetadataExt};
use monty_fs::{
    Mount, MountCallOutcome, MountError, MountMode, MountRoot, MountTable, OverlayState,
};
use monty_proto::{
    MAX_FRAME_LEN, decode_frame_with_budget, encode_to_capped_vec, ext_result_to_proto,
    os_call_from_proto, pb,
};
use monty_types::{
    ExtFunctionResult, MkdirCallArgs, MontyObject, MontyPath, OsFunctionCall, PathBytesDataArgs,
    normalize_virtual_path,
    unstable::{MontyNode, root_node},
};
use serde::{Deserialize, Serialize};
use tempfile::TempDir;

const REQUEST_CONFIGURE: u8 = 0;
const REQUEST_OS_CALL: u8 = 1;
const REQUEST_EXPORT: u8 = 2;
const REQUEST_SHUTDOWN: u8 = 3;

const RESPONSE_RESUME_CALL: u8 = 11;
const RESPONSE_EXPORT: u8 = 12;
const RESPONSE_OK: u8 = 13;
const RESPONSE_ERROR: u8 = 14;

// Match monty-fs's pre-normalization limit. Let the mount table report invalid guest paths.
const MAX_PATH_BYTES: usize = 4096;

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct BridgeConfig {
    mounts: Vec<MountConfig>,
    max_frame_bytes: u32,
    max_files: usize,
    max_file_bytes: u64,
    max_export_bytes: u64,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct MountConfig {
    virtual_path: String,
    mode: MountKind,
    host_path: Option<PathBuf>,
    initial_files: Vec<InitialFile>,
    write_bytes_limit: Option<u64>,
    memory_usage_limit: u64,
    capture_writes: bool,
}

#[derive(Debug, Clone, Copy, Deserialize)]
#[serde(rename_all = "snake_case")]
enum MountKind {
    ReadOnly,
    ReadWrite,
    Overlay,
    Memory,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct InitialFile {
    path: String,
    data_base64: String,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
struct ExportResult {
    files: Vec<ExportFile>,
    omitted: usize,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
struct ExportFile {
    path: String,
    data_base64: String,
}

struct FileSystem {
    table: MountTable,
    // Keep the empty backing directories alive. Even seeded files exist only in the overlay.
    _temporary: Vec<TempDir>,
    // Cloning the opened root lets capture apply a smaller read budget without reopening a host path.
    writable_roots: Vec<CaptureRoot>,
}

struct CaptureRoot {
    root: MountRoot,
    // Monty's virtual stat masks device/inode. Pin a directory for metadata
    // only at registration; all content still comes through the Monty root.
    #[cfg(unix)]
    directory: Dir,
}

fn main() {
    if let Err(error) = run() {
        let _ = write_tagged_frame(
            &mut io::stdout().lock(),
            RESPONSE_ERROR,
            format!("{error:#}").as_bytes(),
            MAX_FRAME_LEN,
        );
        std::process::exit(1);
    }
}

fn run() -> Result<()> {
    let mut reader = io::stdin().lock();
    let mut writer = io::stdout().lock();
    let Some((REQUEST_CONFIGURE, payload)) = read_tagged_frame(&mut reader, MAX_FRAME_LEN)? else {
        bail!("expected a bridge configuration frame");
    };
    let mut config: BridgeConfig =
        serde_json::from_slice(&payload).context("invalid bridge config")?;
    if !(1..=MAX_FRAME_LEN).contains(&config.max_frame_bytes)
        || payload.len() >= config.max_frame_bytes as usize
    {
        bail!("invalid bridge frame limit");
    }
    drop(payload);
    config
        .mounts
        .sort_by_key(|m| std::cmp::Reverse(m.virtual_path.len()));
    let mut fs = build_mount_table(&config.mounts)?;
    let mut changed_paths = BTreeSet::new();
    write_tagged_frame(&mut writer, RESPONSE_OK, &[], config.max_frame_bytes)?;

    while let Some((tag, payload)) = read_tagged_frame(&mut reader, config.max_frame_bytes)? {
        match tag {
            REQUEST_OS_CALL => {
                let call: pb::OsCall =
                    decode_frame_with_budget(&payload, 4 * config.max_frame_bytes as usize)
                        .context("invalid Monty OS call frame")?;
                let (call_id, call) = os_call_from_proto(call).context("invalid Monty OS call")?;
                let change = pending_change(&mut fs.table, &call, &config.mounts);
                let (result, values) = match fs.table.handle_os_call(call) {
                    MountCallOutcome::Handled(Ok(value)) => {
                        if let Some(change) = change {
                            change.record(&mut changed_paths, &config.mounts);
                        }
                        ext_result_to_proto(ExtFunctionResult::Return(value))
                    }
                    MountCallOutcome::Handled(Err(error)) => {
                        ext_result_to_proto(ExtFunctionResult::Error(error.into_exception()))
                    }
                    MountCallOutcome::NotHandled(_) => (
                        pb::ExtFunctionResult {
                            kind: Some(pb::ext_function_result::Kind::NotHandled(pb::Unit {})),
                        },
                        None,
                    ),
                };

                let response = pb::ClientRequest {
                    kind: Some(pb::client_request::Kind::ResumeCall(pb::ResumeCall {
                        call_id,
                        result: Some(result),
                        values,
                    })),
                    traceparent: None,
                };
                let body =
                    encode_to_capped_vec(&response).context("failed to encode mount response")?;
                write_tagged_frame(
                    &mut writer,
                    RESPONSE_RESUME_CALL,
                    &body,
                    config.max_frame_bytes,
                )?;
            }
            REQUEST_EXPORT => {
                let export = export_changed_files(&mut fs, &changed_paths, &config)?;
                let body =
                    serde_json::to_vec(&export).context("failed to encode exported files")?;
                write_tagged_frame(&mut writer, RESPONSE_EXPORT, &body, config.max_frame_bytes)?;
            }
            REQUEST_SHUTDOWN => {
                write_tagged_frame(&mut writer, RESPONSE_OK, &[], config.max_frame_bytes)?;
                return Ok(());
            }
            other => bail!("unsupported bridge request tag {other}"),
        }
    }

    Ok(())
}

fn build_mount_table(configs: &[MountConfig]) -> Result<FileSystem> {
    let mut table = MountTable::new();
    let mut temp_dirs = Vec::new();
    let mut writable_roots = Vec::new();

    for config in configs {
        let (host_path, mode) = match config.mode {
            MountKind::ReadOnly => (required_host_path(config)?, MountMode::ReadOnly),
            MountKind::ReadWrite => (required_host_path(config)?, MountMode::ReadWrite),
            MountKind::Overlay => (
                required_host_path(config)?,
                MountMode::OverlayMemory(OverlayState::new()),
            ),
            MountKind::Memory => {
                if config.host_path.is_some() {
                    bail!(
                        "memory mount '{}' must not specify hostPath",
                        config.virtual_path
                    );
                }
                let temp = tempfile::tempdir()
                    .context("failed to create memory-mount backing directory")?;
                let path = temp.path().to_owned();
                temp_dirs.push(temp);
                (path, MountMode::OverlayMemory(OverlayState::new()))
            }
        };

        if !matches!(config.mode, MountKind::Memory) && !config.initial_files.is_empty() {
            bail!(
                "initialFiles are supported only for memory mounts ('{}')",
                config.virtual_path
            );
        }

        let (seeds, seed_bytes) = initial_files(config, configs)?;
        let write_limit = config
            .write_bytes_limit
            .map(|limit| limit.saturating_add(seed_bytes));
        let mount = Mount::new(&config.virtual_path, &host_path, mode, write_limit)
            .with_context(|| format!("invalid mount '{}'", config.virtual_path))?
            .with_memory_usage_limit(config.memory_usage_limit);
        if config.capture_writes && matches!(config.mode, MountKind::ReadWrite) {
            writable_roots.push(CaptureRoot {
                root: mount.root().clone(),
                #[cfg(unix)]
                directory: Dir::open_ambient_dir(&host_path, cap_std::ambient_authority())?,
            });
        }
        table.push_mount(mount)?;
        for seed in seeds {
            if let Some((parent, _)) = seed.path.rsplit_once('/')
                && parent != config.virtual_path
                && !parent.is_empty()
            {
                handle_internal_call(
                    &mut table,
                    OsFunctionCall::Mkdir(MkdirCallArgs {
                        path: MontyPath::new(parent.to_owned()),
                        parents: true,
                        exist_ok: true,
                    }),
                )?;
            }
            handle_internal_call(&mut table, OsFunctionCall::WriteBytes(seed))?;
        }
    }
    Ok(FileSystem {
        table,
        _temporary: temp_dirs,
        writable_roots,
    })
}

fn required_host_path(config: &MountConfig) -> Result<PathBuf> {
    config
        .host_path
        .clone()
        .with_context(|| format!("mount '{}' requires hostPath", config.virtual_path))
}

// Seeding the overlay is not a guest write. Charge each initial directory only once.
fn initial_files(
    config: &MountConfig,
    configs: &[MountConfig],
) -> Result<(Vec<PathBytesDataArgs>, u64)> {
    let mut seeds = Vec::new();
    let mut bytes = 0;
    let mut parents = BTreeSet::new();
    for file in &config.initial_files {
        let relative = validate_relative_path(&file.path)?;
        parents.extend(
            relative
                .ancestors()
                .skip(1)
                .filter(|p| !p.as_os_str().is_empty()),
        );
        let path = format!(
            "{}/{}",
            config.virtual_path.trim_end_matches('/'),
            file.path
        );
        if find_mount(&path, configs).is_none_or(|m| m.virtual_path != config.virtual_path) {
            bail!("initial file overlaps another mount");
        }
        let data = BASE64.decode(&file.data_base64)?;
        bytes += data.len() as u64;
        seeds.push(PathBytesDataArgs {
            path: MontyPath::new(path),
            data,
        });
    }
    bytes += parents.len() as u64 * monty_fs::DIRECTORY_WRITE_BYTES as u64;
    Ok((seeds, bytes))
}

fn validate_relative_path(path: &str) -> Result<&Path> {
    if path.is_empty() || path.len() > MAX_PATH_BYTES || path.contains(['\0', '\\']) {
        bail!("invalid initial file path");
    }
    let parsed = Path::new(path);
    if parsed.is_absolute()
        || parsed
            .components()
            .any(|component| !matches!(component, Component::Normal(_)))
    {
        bail!("initial file path must be a clean relative path: '{path}'");
    }
    Ok(parsed)
}

enum Change {
    Write(String),
    Remove(String),
    Rename(String, String),
}

impl Change {
    fn record(self, changed: &mut BTreeSet<String>, mounts: &[MountConfig]) {
        match self {
            Self::Write(path) => {
                changed.insert(path);
            }
            Self::Remove(path) => {
                changed.remove(&path);
            }
            Self::Rename(src, dst) => {
                changed.remove(&src);
                // A directory move cannot move a nested mount or create files inside one.
                let owner = |path: &str| find_mount(path, mounts).map(|m| &m.virtual_path);
                let prefix = format!("{src}/");
                let children: Vec<_> = changed
                    .range(prefix.clone()..)
                    .take_while(|path| path.starts_with(&prefix))
                    .filter(|path| owner(path) == owner(&src))
                    .cloned()
                    .collect();
                for child in children {
                    changed.remove(&child);
                    let moved = format!("{dst}{}", &child[src.len()..]);
                    if owner(&moved) == owner(&dst) {
                        changed.insert(moved);
                    }
                }
                changed.insert(dst);
            }
        }
    }
}

fn pending_change(
    table: &mut MountTable,
    call: &OsFunctionCall,
    mounts: &[MountConfig],
) -> Option<Change> {
    use OsFunctionCall as Op;
    let raw = call.fs_primary_path()?;
    if raw.len() > MAX_PATH_BYTES
        || call
            .rename_destination()
            .is_some_and(|dst| dst.len() > MAX_PATH_BYTES)
    {
        return None;
    }
    let path = normalize_virtual_path(raw);
    if !find_mount(&path, mounts).is_some_and(|mount| mount.capture_writes) {
        return None;
    }
    // Even an empty append can create a file. Only a definite absence counts;
    // let the original guest call report any path error from this probe.
    let mut missing = || matches!(predicate(table, Op::Exists(raw.into())), Ok(false));
    match call {
        Op::WriteText(_) | Op::WriteBytes(_) | Op::CreateExclusive(_) => {
            Some(Change::Write(path.into_owned()))
        }
        Op::AppendText(a) if !a.data.is_empty() || missing() => {
            Some(Change::Write(path.into_owned()))
        }
        Op::AppendBytes(a) if !a.data.is_empty() || missing() => {
            Some(Change::Write(path.into_owned()))
        }
        Op::WriteBytesAt(a) if !a.data.is_empty() => Some(Change::Write(path.into_owned())),
        Op::Open(a) if a.mode.truncate() => Some(Change::Write(path.into_owned())),
        Op::Open(a) if a.mode.is_append() && missing() => Some(Change::Write(path.into_owned())),
        Op::Unlink(_) => Some(Change::Remove(path.into_owned())),
        Op::Rename(a) => {
            let dst = normalize_virtual_path(&a.dst);
            (path != dst).then(|| Change::Rename(path.into_owned(), dst.into_owned()))
        }
        _ => None,
    }
}

fn find_mount<'a>(path: &str, mounts: &'a [MountConfig]) -> Option<&'a MountConfig> {
    mounts
        .iter()
        .find(|m| path_matches_mount(path, &m.virtual_path))
}

fn path_matches_mount(path: &str, mount: &str) -> bool {
    mount == "/" || path == mount || path.strip_prefix(mount).is_some_and(|s| s.starts_with('/'))
}

fn export_changed_files(
    fs: &mut FileSystem,
    changed_paths: &BTreeSet<String>,
    config: &BridgeConfig,
) -> Result<ExportResult> {
    let mut files = Vec::new();
    let mut omitted = 0;
    let mut remaining = config.max_export_bytes;
    #[cfg(unix)]
    let mut identities = BTreeSet::new();
    // Reserve the tag, envelope and omitted counter. Charge escaped paths as well as file data.
    let mut frame_left = (config.max_frame_bytes as usize).saturating_sub(64);

    'paths: for path in changed_paths {
        let Some(mount) = find_mount(path, &config.mounts).filter(|m| m.capture_writes) else {
            continue;
        };
        for (end, _) in path
            .match_indices('/')
            .skip(1)
            .chain(std::iter::once((path.len(), "")))
        {
            if end > mount.virtual_path.len() {
                let linked = predicate(
                    &mut fs.table,
                    OsFunctionCall::IsSymlink(MontyPath::new(path[..end].to_owned())),
                );
                if capture_result(linked, &mut omitted)? != Some(false) {
                    continue 'paths;
                }
            }
        }
        // Monty's IsFile also returns false on access errors. Stat first so a
        // denied lookup is counted rather than mistaken for a missing file.
        let stat = handle_internal_call(
            &mut fs.table,
            OsFunctionCall::Stat(MontyPath::new(path.clone())),
        );
        let Some(stat) = capture_result(stat, &mut omitted)? else {
            continue;
        };
        let is_file = predicate(
            &mut fs.table,
            OsFunctionCall::IsFile(MontyPath::new(path.clone())),
        );
        if capture_result(is_file, &mut omitted)? != Some(true) {
            continue;
        }
        let capture = fs
            .writable_roots
            .iter()
            .find(|r| r.root.virtual_path() == mount.virtual_path);
        #[cfg(unix)]
        if let Some(root) = capture {
            let relative = path[mount.virtual_path.len()..].trim_start_matches('/');
            let metadata = root
                .directory
                .symlink_metadata(relative)
                .map_err(|err| MountError::Io(err, path.clone()).into());
            let Some(metadata) = capture_result(metadata, &mut omitted)? else {
                continue;
            };
            if !metadata.is_file() || !identities.insert((metadata.dev(), metadata.ino())) {
                continue;
            }
        }
        if files.len() >= config.max_files {
            omitted += 1;
            continue;
        }

        let overhead = serde_json::to_vec(path)?.len() + 32;
        let limit = config
            .max_file_bytes
            .min(remaining)
            .min(mount.memory_usage_limit)
            .min((frame_left.saturating_sub(overhead) / 4 * 3) as u64);
        let size = stat
            .as_ref()
            .items()
            .and_then(|items| items.get(6)?.as_int())
            .context("invalid st_size in Monty stat result")?;
        if overhead > frame_left || u64::try_from(size)? > limit {
            omitted += 1;
            continue;
        }
        let mut bounded = MountTable::new();
        let table = if let Some(root) = capture {
            bounded.push_mount(
                Mount::with_root(root.root.clone(), MountMode::ReadOnly, None)
                    .with_memory_usage_limit(limit),
            )?;
            &mut bounded
        } else {
            &mut fs.table
        };
        let value = handle_internal_call(
            table,
            OsFunctionCall::ReadBytes(MontyPath::new(path.clone())),
        );
        let Some(value) = capture_result(value, &mut omitted)? else {
            continue;
        };
        let MontyNode::Bytes(data) = root_node(&value) else {
            bail!("expected bytes from mount export");
        };
        if data.len() as u64 > limit {
            omitted += 1;
            continue;
        }
        remaining -= data.len() as u64;
        let data_base64 = BASE64.encode(data);
        frame_left -= overhead + data_base64.len();
        files.push(ExportFile {
            path: path.clone(),
            data_base64,
        });
    }

    Ok(ExportResult { files, omitted })
}

fn capture_result<T>(result: Result<T>, omitted: &mut usize) -> Result<Option<T>> {
    let error = match result {
        Ok(value) => return Ok(Some(value)),
        Err(error) => error,
    };
    match error.downcast_ref::<MountError>() {
        Some(MountError::MemoryUsageLimitExceeded(_)) => *omitted += 1,
        Some(MountError::Io(err, _)) => match err.kind() {
            io::ErrorKind::NotFound
            | io::ErrorKind::NotADirectory
            | io::ErrorKind::IsADirectory => {}
            io::ErrorKind::PermissionDenied => *omitted += 1,
            _ => return Err(error),
        },
        _ => return Err(error),
    }
    Ok(None)
}

fn handle_internal_call(mounts: &mut MountTable, call: OsFunctionCall) -> Result<MontyObject> {
    match mounts.handle_os_call(call) {
        MountCallOutcome::Handled(Ok(value)) => Ok(value),
        MountCallOutcome::Handled(Err(error)) => Err(error.into()),
        MountCallOutcome::NotHandled(_) => bail!("internal call outside mounted filesystem"),
    }
}

fn predicate(mounts: &mut MountTable, call: OsFunctionCall) -> Result<bool> {
    handle_internal_call(mounts, call)?
        .as_ref()
        .as_bool()
        .context("expected filesystem predicate result")
}

fn read_tagged_frame(
    reader: &mut impl Read,
    max_frame_bytes: u32,
) -> Result<Option<(u8, Vec<u8>)>> {
    let mut prefix = [0u8; 4];
    let mut read = 0usize;
    while read < prefix.len() {
        let count = reader.read(&mut prefix[read..])?;
        if count == 0 {
            return if read == 0 {
                Ok(None)
            } else {
                bail!("truncated bridge frame prefix")
            };
        }
        read += count;
    }

    let length = u32::from_le_bytes(prefix);
    if length == 0 || length > max_frame_bytes {
        bail!("bridge frame length {length} is outside 1..={max_frame_bytes}");
    }
    let mut tag = [0];
    reader.read_exact(&mut tag)?;
    let mut body = vec![0u8; length as usize - 1];
    reader.read_exact(&mut body)?;
    Ok(Some((tag[0], body)))
}

fn write_tagged_frame(
    writer: &mut impl Write,
    tag: u8,
    payload: &[u8],
    max_frame_bytes: u32,
) -> Result<()> {
    let length = 1usize.saturating_add(payload.len());
    if length > max_frame_bytes as usize {
        bail!("bridge response frame of {length} bytes exceeds {max_frame_bytes}");
    }
    writer.write_all(&(length as u32).to_le_bytes())?;
    writer.write_all(&[tag])?;
    writer.write_all(payload)?;
    writer.flush()?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use monty_types::{FileMode, OpenCallArgs, PathStringDataArgs};

    fn memory_mount(path: &str) -> MountConfig {
        MountConfig {
            virtual_path: path.into(),
            mode: MountKind::Memory,
            host_path: None,
            initial_files: Vec::new(),
            write_bytes_limit: Some(4096),
            memory_usage_limit: 1024 * 1024,
            capture_writes: true,
        }
    }

    #[test]
    fn relative_paths_reject_traversal_and_absolute_paths() {
        assert!(validate_relative_path("../secret").is_err());
        assert!(validate_relative_path("/etc/passwd").is_err());
        assert!(validate_relative_path("safe/output.txt").is_ok());
    }

    #[test]
    fn mount_matching_respects_path_boundaries() {
        assert!(path_matches_mount("/data/file.txt", "/data"));
        assert!(path_matches_mount("/data", "/data"));
        assert!(!path_matches_mount("/database/file.txt", "/data"));
    }

    #[test]
    fn seeding_cannot_write_through_a_nested_mount() {
        let mut parent = memory_mount("/data");
        parent.initial_files.push(InitialFile {
            path: "child/seed".into(),
            data_base64: BASE64.encode(b"unexpected"),
        });
        assert!(build_mount_table(&[memory_mount("/data/child"), parent]).is_err());
    }

    #[test]
    fn empty_append_probes_leave_invalid_paths_to_the_guest_and_detect_creation() -> Result<()> {
        let mounts = [memory_mount("/data")];
        let mut fs = build_mount_table(&mounts)?;
        let appends = |path: &str| {
            [
                OsFunctionCall::Open(OpenCallArgs {
                    path: path.into(),
                    mode: FileMode::Append(false),
                }),
                OsFunctionCall::AppendText(PathStringDataArgs {
                    path: path.into(),
                    data: String::new(),
                }),
                OsFunctionCall::AppendBytes(PathBytesDataArgs {
                    path: path.into(),
                    data: Vec::new(),
                }),
            ]
        };
        for call in appends("/data/C:invalid") {
            assert!(pending_change(&mut fs.table, &call, &mounts).is_none());
            assert!(matches!(
                fs.table.handle_os_call(call),
                MountCallOutcome::Handled(Err(MountError::PathEscape { .. }))
            ));
        }

        for call in appends("/data/new") {
            assert!(matches!(
                pending_change(&mut fs.table, &call, &mounts),
                Some(Change::Write(path)) if path == "/data/new"
            ));
            handle_internal_call(&mut fs.table, call.clone())?;
            assert!(pending_change(&mut fs.table, &call, &mounts).is_none());
            handle_internal_call(&mut fs.table, OsFunctionCall::Unlink("/data/new".into()))?;
        }
        Ok(())
    }

    #[test]
    fn rename_preserves_independent_mounts_and_skips_shadowed_outputs() {
        let mounts = [
            memory_mount("/old/nested"),
            memory_mount("/new/other"),
            memory_mount("/"),
        ];
        let mut changed = BTreeSet::from([
            "/old/nested/keep".into(),
            "/old/other/hidden".into(),
            "/old/moved".into(),
        ]);
        Change::Rename("/old".into(), "/new".into()).record(&mut changed, &mounts);
        assert_eq!(
            changed,
            BTreeSet::from([
                "/old/nested/keep".into(),
                "/new/moved".into(),
                "/new".into()
            ])
        );
    }

    #[test]
    fn export_budgets_encoded_bytes_and_skips_missing_files() -> Result<()> {
        let config = BridgeConfig {
            mounts: vec![memory_mount("/data")],
            max_frame_bytes: 512,
            max_files: 1,
            max_file_bytes: 1024,
            max_export_bytes: 1024,
        };
        let mut fs = build_mount_table(&config.mounts)?;
        for (path, size) in [("/data/big", 400), ("/data/small", 8)] {
            handle_internal_call(
                &mut fs.table,
                OsFunctionCall::WriteBytes(PathBytesDataArgs {
                    path: MontyPath::new(path.into()),
                    data: vec![0; size],
                }),
            )?;
        }
        let paths = BTreeSet::from(["/data/big".into(), "/data/small".into(), "/data/z".into()]);
        let result = export_changed_files(&mut fs, &paths, &config)?;
        assert_eq!(result.omitted, 1);
        assert_eq!(result.files.len(), 1);
        assert_eq!(result.files[0].path, "/data/small");
        assert!(serde_json::to_vec(&result)?.len() < config.max_frame_bytes as usize);
        Ok(())
    }

    #[cfg(unix)]
    #[test]
    fn export_counts_host_aliases_only_once_before_applying_limits() -> Result<()> {
        let host = tempfile::tempdir()?;
        let config = BridgeConfig {
            mounts: vec![MountConfig {
                mode: MountKind::ReadWrite,
                host_path: Some(host.path().to_owned()),
                ..memory_mount("/")
            }],
            max_frame_bytes: 512,
            max_files: 2,
            max_file_bytes: 8,
            max_export_bytes: 4,
        };
        let mut fs = build_mount_table(&config.mounts)?;
        std::fs::write(host.path().join("report"), b"ok")?;
        std::fs::hard_link(host.path().join("report"), host.path().join("alias"))?;
        std::fs::write(host.path().join("separate"), b"ok")?;
        let paths = BTreeSet::from(["/alias".into(), "/report".into(), "/separate".into()]);
        let result = export_changed_files(&mut fs, &paths, &config)?;
        assert_eq!(result.omitted, 0);
        assert_eq!(result.files.len(), 2);
        assert_eq!(result.files[1].path, "/separate");
        Ok(())
    }

    #[cfg(unix)]
    #[test]
    fn export_omits_denied_lookups_and_reads_without_losing_other_files() -> Result<()> {
        use std::os::unix::fs::{DirBuilderExt, symlink};

        let host = tempfile::tempdir()?;
        let config = BridgeConfig {
            mounts: vec![MountConfig {
                mode: MountKind::ReadWrite,
                host_path: Some(host.path().to_owned()),
                ..memory_mount("/data")
            }],
            max_frame_bytes: 512,
            max_files: 2,
            max_file_bytes: 1024,
            max_export_bytes: 1024,
        };
        let mut fs = build_mount_table(&config.mounts)?;
        handle_internal_call(
            &mut fs.table,
            OsFunctionCall::CreateExclusive(monty_types::CreateExclusiveCallArgs {
                path: "/data/private".into(),
                mode: FileMode::Write(false),
                permissions: 0o200,
            }),
        )?;
        // Privileged runners may bypass Unix file permissions.
        let read = OsFunctionCall::ReadBytes("/data/private".into());
        if handle_internal_call(&mut fs.table, read).is_ok() {
            return Ok(());
        }
        std::fs::DirBuilder::new()
            .mode(0o600)
            .create(host.path().join("locked"))?;
        std::fs::write(host.path().join("readable"), b"ok")?;
        symlink("readable", host.path().join("link"))?;
        let paths = BTreeSet::from([
            "/data/link".into(),
            "/data/locked/child".into(),
            "/data/private".into(),
            "/data/readable".into(),
            "/data/readable/child".into(),
            "/data".into(),
        ]);

        let result = export_changed_files(&mut fs, &paths, &config)?;
        assert_eq!(result.omitted, 2);
        assert_eq!(result.files.len(), 1);
        assert_eq!(result.files[0].path, "/data/readable");
        Ok(())
    }

    #[test]
    fn capture_skips_replaced_files_but_propagates_unexpected_errors() -> Result<()> {
        let mut omitted = 0;
        let mut capture = |kind: io::ErrorKind| {
            capture_result::<bool>(
                Err(MountError::Io(kind.into(), "/data/changed".into()).into()),
                &mut omitted,
            )
        };
        assert_eq!(capture(io::ErrorKind::IsADirectory)?, None);
        assert_eq!(capture(io::ErrorKind::NotADirectory)?, None);
        assert_eq!(capture(io::ErrorKind::NotFound)?, None);
        assert!(capture(io::ErrorKind::Other).is_err());
        assert_eq!(capture(io::ErrorKind::PermissionDenied)?, None);
        assert_eq!(omitted, 1);
        Ok(())
    }
}
