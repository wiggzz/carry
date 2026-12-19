//! Disk authority for exact history. The page cache and each decoded record are
//! bounded; unrelated sessions are never deserialized on a request. SQLite's
//! rollback journal commits nodes, bindings and checkpoints as one generation.
use super::*;
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Serialize, de::DeserializeOwned};

#[cfg(test)]
#[test]
fn expired_totals_read_each_retained_observation_once() {
    for observations in [16, 64] {
        let directory = tempfile::tempdir().unwrap();
        let store =
            Store::open_policy(&Policy::fixture(directory.path()), HashSet::new(), true).unwrap();
        let owners = 32;
        let primary = carry::core::UsageLedger {
            calls: 7,
            cost_usd: 0.125,
            ..Default::default()
        };
        let data = serde_json::to_vec(&json!({
            "primary":primary, "reviewer":carry::core::UsageLedger::default(),
            "estimate":null, "padding":"x".repeat(8192)
        }))
        .unwrap();
        store.connection.execute_batch("BEGIN").unwrap();
        for n in 0..owners * observations {
            store
                .connection
                .execute(
                    "INSERT INTO records(kind,key,data,at,owner) VALUES('accounting',?1,?2,?3,?4)",
                    params![
                        format!("{n:064x}"),
                        data,
                        store.at,
                        format!("{:064x}", n % owners)
                    ],
                )
                .unwrap();
        }
        store.connection.execute_batch("COMMIT").unwrap();
        for poll in 0..3 {
            let misses = |reset| {
                let (mut current, mut high) = (0, 0);
                // SAFETY: this connection is alive and exclusively used by this test.
                let result = unsafe {
                    rusqlite::ffi::sqlite3_db_status(
                        store.connection.handle(),
                        rusqlite::ffi::SQLITE_DBSTATUS_CACHE_MISS,
                        &mut current,
                        &mut high,
                        reset,
                    )
                };
                assert_eq!(result, rusqlite::ffi::SQLITE_OK);
                current
            };
            misses(1);
            let began = std::time::Instant::now();
            let (totals, usage) = store.expired_accounting_totals().unwrap();
            let reads = misses(0);
            eprintln!(
                "expired-totals-resources: observations={observations} owners={owners} poll={poll} cache_misses={reads} elapsed_us={}",
                began.elapsed().as_micros()
            );
            assert_eq!(totals.excluded_sessions, owners);
            assert_eq!(usage.primary.calls, owners * 7);
            assert!((usage.primary.cost_usd - owners as f64 * 0.125).abs() < 1e-12);
            // A generous deterministic page-read budget, not a machine-speed test.
            // Includes index pages and one bounded latest payload per owner.
            assert!(
                reads < (owners * observations * 12) as i32,
                "latest cumulative selection reread retained payloads: {reads}"
            );
        }
    }
}

pub(super) fn error(e: rusqlite::Error) -> std::io::Error {
    let kind = match &e {
        rusqlite::Error::SqliteFailure(code, _) => match code.code {
            rusqlite::ErrorCode::DiskFull => std::io::ErrorKind::StorageFull,
            rusqlite::ErrorCode::ReadOnly | rusqlite::ErrorCode::PermissionDenied => {
                std::io::ErrorKind::PermissionDenied
            }
            rusqlite::ErrorCode::CannotOpen | rusqlite::ErrorCode::SystemIoFailure => {
                std::io::ErrorKind::Other
            }
            // Unavailable storage is not corrupt data. Conversely, malformed
            // authority/schema/records still fail closed and are never reset.
            _ => std::io::ErrorKind::InvalidData,
        },
        _ => std::io::ErrorKind::InvalidData,
    };
    std::io::Error::new(kind, e)
}

/// Read the physical main file, not a WAL/page-cache reconstruction. The new
/// connection is exclusively borrowed before any pragma, schema or recovery
/// access. SQLite owns both this file and its close/deferred-close lifecycle:
/// opening and dropping an unrelated OS descriptor would cancel POSIX locks
/// held by *other* live SQLite connections in this process.
fn validate_main_header(connection: &mut Connection) -> std::io::Result<()> {
    use rusqlite::ffi;
    let mut header = [0u8; 16];
    let mut file: *mut ffi::sqlite3_file = std::ptr::null_mut();
    // SAFETY: the exclusive connection remains alive throughout this block. The
    // named file-control writes a borrowed sqlite3_file pointer into `file`.
    // Neither pointer escapes; no SQLite call/statement runs concurrently on
    // this connection, and we never close or mutate its VFS file. xRead receives
    // the live file, an exactly sized writable buffer and offset zero.
    let result = unsafe {
        let result = ffi::sqlite3_file_control(
            connection.handle(),
            c"main".as_ptr(),
            ffi::SQLITE_FCNTL_FILE_POINTER,
            (&mut file as *mut *mut ffi::sqlite3_file).cast(),
        );
        if result != ffi::SQLITE_OK {
            return Err(error(rusqlite::Error::SqliteFailure(
                ffi::Error::new(result),
                None,
            )));
        }
        let read = file
            .as_ref()
            .and_then(|file| file.pMethods.as_ref())
            .and_then(|methods| methods.xRead)
            .ok_or_else(|| std::io::Error::other("history authority VFS file unavailable"))?;
        read(file, header.as_mut_ptr().cast(), header.len() as i32, 0)
    };
    if result == ffi::SQLITE_IOERR_SHORT_READ {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidData,
            "incomplete history authority header",
        ));
    }
    if result != ffi::SQLITE_OK {
        return Err(error(rusqlite::Error::SqliteFailure(
            ffi::Error::new(result),
            None,
        )));
    }
    if &header != b"SQLite format 3\0" {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidData,
            "invalid history authority header",
        ));
    }
    Ok(())
}

/// The same capacity policy governs SQL and every external numeric/checkpoint
/// write. It contains no provider, authentication, or client configuration.
#[derive(Clone, Debug)]
pub(crate) struct Policy {
    directory: PathBuf,
    max_record: usize,
    max_nodes: usize,
    age: u64,
    accounting_age: u64,
    disk_limit: u64,
}
impl Policy {
    pub(crate) fn new(config: &ProxyCli) -> Self {
        Self {
            directory: config.state_dir.clone(),
            max_record: config.history_max_bytes as usize,
            max_nodes: config.history_max_nodes as usize,
            age: config.history_max_age_secs,
            accounting_age: config.accounting_max_age_secs,
            disk_limit: config.history_disk_bytes,
        }
    }
    pub(crate) fn directory(&self) -> &Path {
        &self.directory
    }
    #[cfg(test)]
    pub(crate) fn fixture(directory: &Path) -> Self {
        let mut config = <ProxyCli as clap::Parser>::parse_from(["carry"]);
        config.state_dir = directory.to_owned();
        Self::new(&config)
    }
}

#[cfg(test)]
thread_local! {
    static TEST_READS: std::cell::RefCell<BTreeMap<String, u64>> = Default::default();
}
#[cfg(test)]
pub(super) fn test_reads() -> BTreeMap<String, u64> {
    TEST_READS.with(|reads| reads.borrow().clone())
}

pub(super) struct Store {
    pub(super) connection: Connection,
    policy: Policy,
    physical_record_bound: u64,
    publish_record_bound: bool,
    at: u64,
    pins: HashSet<String>,
    retired: std::cell::RefCell<Vec<String>>,
    projected_bytes: std::cell::Cell<u64>,
    reserved_bytes: std::cell::Cell<u64>,
    pending: std::cell::RefCell<BTreeMap<(String, String), Pending>>,
    pending_bytes: std::cell::Cell<usize>,
    path_roots: std::cell::RefCell<HashSet<String>>,
    replaced_tips: std::cell::RefCell<HashSet<String>>,
    settlement: std::cell::Cell<bool>,
}
struct Pending {
    bytes: Vec<u8>,
    at: u64,
    owner: String,
}
// Bound actual SQL pages and WAL copies, not future receipts.
fn write_charge(bytes: u64) -> u64 {
    bytes.saturating_mul(4).saturating_add(16384)
}
// Preserve bounded maintenance/atomicity headroom for retained authority.
// This does not scale with in-flight owners or hypothetical future receipts.
fn maintenance_reserve(physical_record_bound: u64, disk_limit: u64) -> u64 {
    // Keep the transaction's startup charge separate from the complete charge
    // of one deletion. Otherwise the largest admitted rows never fit, even in
    // an empty batch, and the oldest such row permanently blocks collection.
    write_charge(physical_record_bound)
        .saturating_add(65536 + write_charge(0))
        .min(disk_limit / 2)
}
fn admit_extent(
    directory: &Path,
    disk_limit: u64,
    reserved: u64,
    additional: u64,
) -> std::io::Result<()> {
    if disk_bytes(directory, 0)?
        .saturating_add(additional)
        .saturating_add(reserved)
        > disk_limit
    {
        return Err(full());
    }
    #[cfg(unix)]
    if free_bytes(directory)?
        < additional
            .saturating_add(reserved)
            .saturating_add(16 * 1024 * 1024)
    {
        return Err(full());
    }
    Ok(())
}
fn full() -> std::io::Error {
    std::io::Error::new(
        std::io::ErrorKind::StorageFull,
        "durable history disk admission refused; retained evidence was not evicted",
    )
}
fn disk_bytes(directory: &Path, depth: usize) -> std::io::Result<u64> {
    if depth > 16 {
        return Err(full());
    }
    let mut bytes = 0u64;
    for entry in std::fs::read_dir(directory)? {
        let entry = entry?;
        let kind = entry.file_type()?;
        if kind.is_file() {
            bytes = bytes.saturating_add(entry.metadata()?.len());
        } else if kind.is_dir() {
            bytes = bytes
                .saturating_add(entry.metadata()?.len())
                .saturating_add(disk_bytes(&entry.path(), depth + 1)?);
        }
    }
    Ok(bytes)
}
#[cfg(unix)]
fn free_bytes(directory: &Path) -> std::io::Result<u64> {
    use std::os::unix::ffi::OsStrExt;
    let path =
        std::ffi::CString::new(directory.as_os_str().as_bytes()).map_err(std::io::Error::other)?;
    let mut stat = std::mem::MaybeUninit::<libc::statvfs>::uninit();
    // SAFETY: NUL-terminated trusted directory and an output-sized writable slot.
    if unsafe { libc::statvfs(path.as_ptr(), stat.as_mut_ptr()) } != 0 {
        return Err(std::io::Error::last_os_error());
    }
    let stat = unsafe { stat.assume_init() };
    Ok(filesystem_available_bytes(stat.f_bavail, stat.f_frsize))
}
#[cfg(unix)]
fn filesystem_available_bytes(blocks: impl Into<u64>, block_size: impl Into<u64>) -> u64 {
    // statvfs uses different integer widths on Linux and Darwin. Normalize both
    // operands before multiplication so neither target narrows capacity.
    blocks.into().saturating_mul(block_size.into())
}
#[cfg(all(test, unix))]
#[test]
fn filesystem_capacity_preserves_platform_widths_and_saturates() {
    assert_eq!(filesystem_available_bytes(3u32, 1u64 << 33), 3u64 << 33);
    assert_eq!(filesystem_available_bytes(3u64, 4096u64), 12288);
    assert_eq!(filesystem_available_bytes(u32::MAX, u64::MAX), u64::MAX);
    assert_eq!(filesystem_available_bytes(0u32, u64::MAX), 0);
}
pub(super) fn initialize(service: &Service, pins: HashSet<String>) -> std::io::Result<()> {
    let path = service.config.state_dir.join("history.index");
    if !path.exists() {
        return Ok(());
    }
    Store::open(service, pins, false).map(|_| ())
}

impl Store {
    pub(super) fn admit_checkpoint(
        &self,
        directory: &Path,
        bytes: u64,
        reusable: u64,
    ) -> std::io::Result<()> {
        // Explicit files share the SQL record bound used to promise paid
        // settlement capacity, including the full coexisting staged file.
        if bytes > self.policy.max_record as u64 {
            return Err(full());
        }
        self.admit_file(directory, bytes.saturating_sub(reusable))
    }
    pub(super) fn admit_file(&self, directory: &Path, additional: u64) -> std::io::Result<()> {
        if directory != self.policy.directory.as_path() {
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidInput,
                "physical write owner directory mismatch",
            ));
        }
        // External files consume exact new bytes, not SQL page/WAL charges.
        // Keep the connected footprint and the very same paid/maintenance
        // promises used by transaction admission until the writer is finished.
        admit_extent(
            &self.policy.directory,
            self.policy.disk_limit,
            self.reserved_bytes.get(),
            additional,
        )
    }
    fn charge(&self, bytes: u64) -> std::io::Result<()> {
        // Reserve index/overflow pages and WAL copies before SQLite can spill.
        // Refusal rolls back the transaction; it never deletes a younger row.
        let charge = write_charge(bytes);
        let next = self.projected_bytes.get().saturating_add(charge);
        let reserved = self.reserved_bytes.get();
        if next.saturating_add(reserved) > self.policy.disk_limit {
            #[cfg(test)]
            eprintln!(
                "retention-capacity: bytes={bytes} projected={} next={next} reserved={reserved} limit={} physical={:?}",
                self.projected_bytes.get(),
                self.policy.disk_limit,
                disk_bytes(&self.policy.directory, 0)
            );
            return Err(full());
        }
        #[cfg(unix)]
        if free_bytes(&self.policy.directory)?
            < charge
                .saturating_add(reserved)
                .saturating_add(16 * 1024 * 1024)
        {
            return Err(full());
        }
        self.projected_bytes.set(next);
        Ok(())
    }
    pub(super) fn open(
        service: &Service,
        pins: HashSet<String>,
        write: bool,
    ) -> std::io::Result<Self> {
        Self::open_policy(&Policy::new(&service.config), pins, write)
    }
    pub(super) fn open_policy(
        policy: &Policy,
        pins: HashSet<String>,
        write: bool,
    ) -> std::io::Result<Self> {
        let path = &policy.directory.join("history.index");
        let exists = match std::fs::symlink_metadata(path) {
            Ok(metadata) if metadata.is_file() => true,
            Ok(_) => {
                return Err(std::io::Error::other(
                    "history authority is not a regular file",
                ));
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => false,
            Err(e) => return Err(e),
        };
        if !exists && write {
            // The first connection also writes authority: reserve its complete
            // bounded main/WAL/SHM extent before even creating a target.
            admit_extent(
                &policy.directory,
                policy.disk_limit,
                maintenance_reserve(policy.max_record as u64, policy.disk_limit),
                write_charge(16 * 4096),
            )?;
            drop(private_file(path, false)?);
        }
        let mut connection = if exists && !write {
            Connection::open_with_flags(path, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)
        } else if exists || write {
            Connection::open(path)
        } else {
            Connection::open_in_memory()
        }
        .map_err(error)?;
        if exists {
            validate_main_header(&mut connection)?;
        }
        connection
            .busy_timeout(Duration::from_secs(5))
            .map_err(error)?;
        connection.execute_batch("PRAGMA cache_size=-2048; PRAGMA mmap_size=0; PRAGMA temp_store=FILE; PRAGMA synchronous=FULL;").map_err(error)?;
        let version: i64 = connection
            .pragma_query_value(None, "user_version", |row| row.get(0))
            .map_err(error)?;
        if version != 1 && (exists || version != 0) {
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                "unsupported history store version",
            ));
        }
        if version == 0 {
            // Bound schema creation itself, not just its preflight estimate.
            // One transaction limits WAL frames to the new sixteen-page store;
            // normal publication receives the configured page limit below.
            // Keep payloads out of the key B-tree: a WITHOUT ROWID seek can
            // fetch whole overflow records just to compare unrelated keys.
            // V1 queries work on both layouts; do not rebuild existing stores
            // on open or charge an implicit migration to request admission.
            // Include key explicitly to retain the ordering and coverage that
            // WITHOUT ROWID secondary indexes got from the primary key suffix.
            connection.execute_batch("PRAGMA page_size=4096; PRAGMA max_page_count=16; PRAGMA auto_vacuum=INCREMENTAL; PRAGMA journal_mode=WAL; BEGIN IMMEDIATE; CREATE TABLE records(kind TEXT NOT NULL, key TEXT NOT NULL, data BLOB NOT NULL, at INTEGER NOT NULL, owner TEXT NOT NULL, PRIMARY KEY(kind,key));
                CREATE INDEX records_age ON records(kind,at,key);
                CREATE INDEX records_owner ON records(kind,owner,key);
                PRAGMA user_version=1; COMMIT;").map_err(error)?;
        }
        if write {
            let pages = (policy.disk_limit / 4096).max(16);
            connection
                .pragma_update(None, "max_page_count", pages)
                .map_err(error)?;
        }
        // Physical maintenance promises survive a lower decode bound. Persist
        // this scalar with successful publications; existing stores bootstrap
        // from lengths once, without decoding their payloads. Normal opens use
        // the primary-key lookup rather than rescanning the retained corpus.
        let stored_bound: Option<Option<Vec<u8>>> = connection.query_row(
            "SELECT CASE WHEN length(data)<=20 THEN data ELSE NULL END FROM records WHERE kind='metadata' AND key='physical_record_bound'",
            [], |row| row.get(0),
        ).optional().map_err(error)?;
        let recorded = match stored_bound {
            Some(bytes) => Some(serde_json::from_slice::<u64>(&bytes.ok_or_else(|| {
                std::io::Error::new(
                    std::io::ErrorKind::InvalidData,
                    "invalid physical record bound",
                )
            })?)?),
            None => None,
        };
        let retained_bound = match recorded {
            Some(bound) => bound,
            None => connection
                .query_row(
                    "SELECT coalesce(max(length(data)),0) FROM records",
                    [],
                    |row| row.get::<_, u64>(0),
                )
                .map_err(error)?,
        };
        let physical_record_bound = retained_bound.max(policy.max_record as u64);
        Ok(Self {
            connection,
            policy: policy.clone(),
            physical_record_bound,
            publish_record_bound: recorded != Some(physical_record_bound),
            at: now(),
            reserved_bytes: std::cell::Cell::new(maintenance_reserve(
                physical_record_bound,
                policy.disk_limit,
            )),
            pins,
            retired: Default::default(),
            projected_bytes: Default::default(),
            pending: Default::default(),
            pending_bytes: Default::default(),
            path_roots: Default::default(),
            replaced_tips: Default::default(),
            settlement: Default::default(),
        })
    }
    pub(super) fn get<T: DeserializeOwned>(
        &self,
        kind: &str,
        key: &str,
    ) -> std::io::Result<Option<T>> {
        #[cfg(test)]
        TEST_READS.with(|reads| *reads.borrow_mut().entry(kind.to_owned()).or_default() += 1);
        if let Some(record) = self.pending.borrow().get(&(kind.into(), key.into())) {
            return serde_json::from_slice(&record.bytes)
                .map(Some)
                .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidData, e));
        }
        let bytes: Option<(usize, Option<Vec<u8>>)> = self
            .connection
            .query_row(
                "SELECT length(data), CASE WHEN length(data)<=?3 THEN data ELSE NULL END FROM records WHERE kind=?1 AND key=?2",
                params![kind, key, self.policy.max_record as i64],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()
            .map_err(error)?;
        let Some((length, data)) = bytes else {
            return Ok(None);
        };
        if length > self.policy.max_record {
            return Err(std::io::Error::new(
                std::io::ErrorKind::StorageFull,
                "retained history record exceeds working-set bound",
            ));
        }
        let data = data.ok_or_else(|| {
            std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                "missing history record data",
            )
        })?;
        serde_json::from_slice(&data)
            .map(Some)
            .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidData, e))
    }
    pub(super) fn live(&self, kind: &str, key: &str) -> std::io::Result<bool> {
        let row: Option<(u64, String)> = self
            .connection
            .query_row(
                "SELECT at,owner FROM records WHERE kind=?1 AND key=?2",
                params![kind, key],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()
            .map_err(error)?;
        Ok(row.is_some_and(|(at, owner)| {
            self.pins.contains(&owner) || at > self.at || self.at - at < self.policy.age
        }))
    }
    pub(super) fn dashboard_validity(&self) -> std::io::Result<dashboard_cache::Validity> {
        let mut expires_at = None;
        // These are the age-dependent reads used by dashboard projections.
        // Indexed min(at) seeks avoid decoding any history/accounting payloads.
        // Pinned rows can cause an early rebuild, but never extend cache life.
        for (kind, lifetime) in [
            ("owners", self.policy.age),
            ("snapshots", self.policy.age),
            ("reviews", self.policy.age),
            // Accounting uses an inclusive cutoff; raw live() is exclusive.
            ("accounting", self.policy.accounting_age.saturating_add(1)),
        ] {
            let first: Option<u64> = self
                .connection
                .query_row(
                    "SELECT min(at) FROM records WHERE kind=?1 AND at>=?2",
                    params![
                        kind,
                        self.at
                            .checked_sub(lifetime)
                            .map_or(0, |cutoff| cutoff.saturating_add(1))
                    ],
                    |row| row.get(0),
                )
                .map_err(error)?;
            if let Some(expiry) = first.and_then(|at| at.checked_add(lifetime)) {
                expires_at = Some(expires_at.map_or(expiry, |prior: u64| prior.min(expiry)));
            }
        }
        Ok(dashboard_cache::Validity {
            built_at: self.at,
            expires_at,
        })
    }
    pub(super) fn contains(&self, kind: &str, key: &str) -> std::io::Result<bool> {
        if self
            .pending
            .borrow()
            .contains_key(&(kind.into(), key.into()))
        {
            return Ok(true);
        }
        self.connection
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM records WHERE kind=?1 AND key=?2)",
                params![kind, key],
                |r| r.get(0),
            )
            .map_err(error)
    }
    pub(super) fn put(
        &self,
        kind: &str,
        key: &str,
        value: &impl Serialize,
        at: u64,
        owner: &str,
    ) -> std::io::Result<()> {
        let bytes = serde_json::to_vec(value)?;
        if bytes.len() > self.policy.max_record {
            return Err(std::io::Error::new(
                std::io::ErrorKind::StorageFull,
                "history record exceeds working-set bound",
            ));
        }
        // The publication working set is bounded independently of the retained
        // corpus: two paths, checkpoint, accounting and their small metadata.
        // Stage bytes once so admission and SQLite consume the same payloads.
        let key = (kind.to_owned(), key.to_owned());
        let mut pending = self.pending.borrow_mut();
        let old = pending.get(&key).map_or(0, |record| {
            record.bytes.len() + record.owner.len() + key.0.len() + key.1.len()
        });
        let next = self
            .pending_bytes
            .get()
            .saturating_sub(old)
            .saturating_add(bytes.len() + owner.len() + key.0.len() + key.1.len());
        if next > self.policy.max_record.saturating_mul(8) {
            return Err(full());
        }
        self.pending_bytes.set(next);
        pending.insert(
            key,
            Pending {
                bytes,
                at,
                owner: owner.into(),
            },
        );
        Ok(())
    }
    pub(super) fn replace_tip(&self, owner: &str) {
        self.replaced_tips.borrow_mut().insert(owner.into());
    }
    pub(super) fn insert(&self, namespace: &str, input: &[Value]) -> std::io::Result<Vec<String>> {
        if input.len() > self.policy.max_nodes {
            return Err(std::io::Error::new(
                std::io::ErrorKind::StorageFull,
                "history path exceeds working-set bound",
            ));
        }
        let keys = super::path(namespace, input);
        // Include existing intermediate nodes too: a newly staged frontier is
        // not in SQL yet, so maintenance cannot follow its parent from SQL.
        self.path_roots.borrow_mut().extend(keys.iter().cloned());
        let mut parent = namespace.to_owned();
        for (key, value) in keys.iter().zip(input) {
            // Nodes are content-addressed and immutable. Republishing a path
            // must neither reserve another write nor refresh its original age;
            // live references, not node rewrites, keep ancestry reachable.
            if !self.contains("nodes", key)? {
                self.put(
                    "nodes",
                    key,
                    &json!({"parent":parent,"value":value}),
                    self.at,
                    "",
                )?;
            }
            parent = key.clone();
        }
        Ok(keys)
    }
    pub(super) fn ancestry(&self, namespace: &str, frontier: &str) -> std::io::Result<Vec<Value>> {
        let mut key = frontier.to_owned();
        let mut values = Vec::new();
        let mut bytes = 0usize;
        while key != namespace {
            if values.len() >= self.policy.max_nodes {
                return Err(std::io::Error::other(
                    "history ancestry exceeds working-set bound",
                ));
            }
            let node: Value = self
                .get("nodes", &key)?
                .ok_or_else(|| std::io::Error::other("history ancestry unavailable"))?;
            bytes = bytes.saturating_add(serde_json::to_vec(&node)?.len());
            if bytes > self.policy.max_record {
                return Err(std::io::Error::other("history ancestry exceeds byte bound"));
            }
            values.push(node["value"].clone());
            key = node["parent"]
                .as_str()
                .ok_or_else(|| std::io::Error::other("invalid ancestry"))?
                .to_owned();
        }
        values.reverse();
        Ok(values)
    }
    pub(super) fn account(&self, id: &str, session: &Session) -> std::io::Result<()> {
        if session.primary.calls == 0 && session.shadow.calls == 0 {
            return Ok(());
        }
        let mut provenance = session
            .request_evidence
            .as_ref()
            .map(serde_json::to_value)
            .transpose()?;
        if let Some(Value::Object(fields)) = &mut provenance {
            // Retain the journal binding and latest fact, not the entire suffix.
            let last = fields
                .remove("observations")
                .and_then(|v| v.as_array().and_then(|a| a.last()).cloned());
            fields.insert("latest_observation".into(), last.unwrap_or(Value::Null));
            fields.remove("numeric_pending");
        }
        let estimate = session
            .request_evidence
            .as_ref()
            .map(|e| e.snapshot().dashboard(false));
        // Identify frozen numeric coverage, not the mutable dispatch/journal
        // cursor. Corrected coverage is a new observation even when native
        // money is unchanged; dispatch alone is not a settled observation.
        let identity = super::hash(&(
            id,
            &session.primary,
            &session.shadow,
            session.completed_requests,
            session.failed_primaries,
            &estimate,
            crate::proxy_savings::accounting_policy(),
        ));
        let invalid = || {
            std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                "invalid accounting sequence authority",
            )
        };
        // Even an immediate-repeat save must validate the sequence authority
        // before allowing another dispatch. Dedup is not a corruption bypass.
        let clock = self.get::<Value>("metadata", "accounting_clock")?;
        let (previous, previous_at) = if let Some(clock) = clock {
            (
                clock["sequence"].as_u64().ok_or_else(invalid)?,
                clock["at"].as_u64().ok_or_else(invalid)?,
            )
        } else {
            let existing: bool = self
                .connection
                .query_row(
                    "SELECT EXISTS(SELECT 1 FROM records WHERE kind='accounting')",
                    [],
                    |r| r.get(0),
                )
                .map_err(error)?;
            if existing {
                return Err(invalid());
            }
            (0, 0)
        };
        if let Some(marker) = self.get::<Value>("accounted", &identity)? {
            let sequence = marker["sequence"].as_u64().ok_or_else(invalid)?;
            // Set membership is not observation identity: A -> B -> A must
            // retain the final transition, including a cumulative decrease or
            // recovered coverage. Only suppress this owner's immediate repeat.
            let latest: Option<String> = self.connection.query_row(
                "SELECT key FROM records INDEXED BY records_owner WHERE kind='accounting' AND owner=?1 ORDER BY key DESC LIMIT 1",
                [id], |row| row.get(0),
            ).optional().map_err(error)?;
            if latest == Some(format!("{sequence:064x}")) {
                return Ok(());
            }
        }
        let sequence = previous.checked_add(1).ok_or_else(full)?;
        let order_at = self.at.max(previous_at);
        let key = format!("{sequence:064x}");
        self.put(
            "accounted",
            &identity,
            &json!({"sequence":sequence}),
            order_at,
            id,
        )?;
        self.put(
            "metadata",
            "accounting_clock",
            &json!({"sequence":sequence,"at":order_at}),
            order_at,
            "",
        )?;
        self.put("accounting", &key, &json!({
            "version":1, "owner":id, "at":self.at, "sequence":sequence, "order_at":order_at,
            "basis":"immutable_cumulative_observation_not_additive_receipts",
            "producer_version":env!("CARGO_PKG_VERSION"),
            "estimator_policy":crate::proxy_savings::accounting_policy(),
            "primary":session.primary, "reviewer":session.shadow,
            "completed_requests":session.completed_requests, "failed_primaries":session.failed_primaries,
            "estimate":estimate, "numeric_provenance":provenance,
            "last_primary_dispatch":session.last_primary_dispatch,
            "last_reviewer_dispatch":session.last_reviewer_dispatch
        }), order_at, id)
    }
    pub(super) fn expired_accounting_has_owner(&self, id: &str) -> std::io::Result<bool> {
        if self.live("owners", id)? {
            return Ok(false);
        }
        self.connection.query_row(
            "SELECT EXISTS(SELECT 1 FROM records INDEXED BY records_owner WHERE kind='accounting' AND owner=?1 AND at>=?2)",
            params![id, self.at.saturating_sub(self.policy.accounting_age)],
            |row| row.get(0),
        ).map_err(error)
    }
    pub(super) fn expired_accounting_totals(
        &self,
    ) -> std::io::Result<(crate::proxy_savings::DashboardTotals, DashboardUsage)> {
        // Stream one frozen cumulative observation per expired raw owner.
        // Live owners are projected through their current authority instead;
        // prior comparison coverage cannot override a current unknown window.
        // The SQL owner index selects on disk, not in a process-sized map.
        // Publication makes sequence keys and order_at monotonic together.
        // Fold the covering owner/key index before fetching any payload. An
        // age scan with a correlated anti-join rereads each owner's historical
        // payloads quadratically, even with an owner-bound inner scan.
        // CROSS JOIN keeps the grouped index fold as a streaming coroutine,
        // followed by one primary-key payload lookup per owner, not a temporary
        // population-sized result. Apply retention to that latest observation.
        let mut statement = self
            .connection
            .prepare(
                "SELECT length(r.data),CASE WHEN length(r.data)<=?1 THEN r.data ELSE NULL END,r.owner
             FROM (SELECT max(key) AS key FROM records INDEXED BY records_owner
                   WHERE kind='accounting' GROUP BY owner) latest
             CROSS JOIN records r ON r.kind='accounting' AND r.key=latest.key
             WHERE r.at>=?2",
            )
            .map_err(error)?;
        let mut rows = statement
            .query(params![
                self.policy.max_record as u64,
                self.at.saturating_sub(self.policy.accounting_age)
            ])
            .map_err(error)?;
        let mut totals = crate::proxy_savings::DashboardTotals::default();
        let mut usage = DashboardUsage::default();
        while let Some(row) = rows.next().map_err(error)? {
            let owner: String = row.get(2).map_err(error)?;
            if self.live("owners", &owner)? {
                continue;
            }
            if row.get::<_, usize>(0).map_err(error)? > self.policy.max_record {
                return Err(full());
            }
            let data: Vec<u8> = row.get(1).map_err(error)?;
            #[derive(serde::Deserialize)]
            struct Observation {
                primary: carry::core::UsageLedger,
                reviewer: carry::core::UsageLedger,
                estimate: Option<crate::proxy_savings::DashboardEstimate>,
            }
            let observation: Observation = serde_json::from_slice(&data)?;
            usage.observe(&observation.primary, &observation.reviewer)?;
            if let Some(estimate) = observation.estimate {
                totals.observe(&estimate);
            } else {
                totals.excluded_sessions += 1;
                totals.unavailable_whole_windows(1);
            }
        }
        Ok((totals, usage))
    }
    pub(super) fn accounting_window(&self, start: u64, end: u64) -> std::io::Result<Value> {
        let cutoff = self.at.saturating_sub(self.policy.accounting_age);
        // records_owner provides bounded disk-backed owner ordering. Sequence
        // keys order immutable observations, including same-second revisions.
        let mut statement = self.connection.prepare(
            "SELECT owner,key,at,length(data),CASE WHEN length(data)<=?1 THEN data ELSE NULL END
             FROM records INDEXED BY records_owner WHERE kind='accounting' AND at>=?2 ORDER BY owner,key"
        ).map_err(error)?;
        let mut rows = statement
            .query(params![self.policy.max_record as u64, cutoff])
            .map_err(error)?;
        let mut window = accounting::Window::new(start, end, cutoff);
        while let Some(row) = rows.next().map_err(error)? {
            if row.get::<_, usize>(3).map_err(error)? > self.policy.max_record {
                return Err(full());
            }
            let owner: String = row.get(0).map_err(error)?;
            let key: String = row.get(1).map_err(error)?;
            let at = row.get(2).map_err(error)?;
            let data: Vec<u8> = row.get(4).map_err(error)?;
            window.observe(&owner, &key, at, &data)?;
        }
        window.finish()
    }
    pub(super) fn accounting_page(
        &self,
        after_at: u64,
        after_key: &str,
        limit: usize,
    ) -> std::io::Result<Value> {
        let mut statement=self.connection.prepare("SELECT key,at,length(data),CASE WHEN length(data)<=?1 THEN data ELSE NULL END FROM records WHERE kind='accounting' AND at>=?2 AND (at>?3 OR (at=?3 AND key>?4)) ORDER BY at,key LIMIT ?5").map_err(error)?;
        let mut rows = statement
            .query(params![
                self.policy.max_record as u64,
                self.at.saturating_sub(self.policy.accounting_age),
                after_at,
                after_key,
                (limit + 1) as u64
            ])
            .map_err(error)?;
        let mut records = Vec::new();
        let mut bytes = 0usize;
        let mut next = None;
        let mut more = false;
        while let Some(row) = rows.next().map_err(error)? {
            let length: usize = row.get(2).map_err(error)?;
            if length > self.policy.max_record {
                return Err(std::io::Error::other(
                    "accounting record exceeds working-set bound",
                ));
            }
            if records.len() == limit
                || (!records.is_empty() && bytes.saturating_add(length) > self.policy.max_record)
            {
                more = true;
                break;
            }
            let data: Vec<u8> = row.get(3).map_err(error)?;
            records.push(serde_json::from_slice::<Value>(&data)?);
            bytes += data.len();
            next = Some(
                json!({"after_at":row.get::<_,u64>(1).map_err(error)?,"after_key":row.get::<_,String>(0).map_err(error)?}),
            );
        }
        Ok(
            json!({"records":records,"has_more":more,"next":if more{next}else{None},"basis":"immutable cumulative observations; select one observation per owner and time, never sum snapshots", "accounting_retention_secs":self.policy.accounting_age,"raw_history_retention_secs":self.policy.age}),
        )
    }
    fn expire(&self, kind: &str, cutoff: u64, budget: &mut u64) -> std::io::Result<Vec<String>> {
        // Protect ancestry by reachability, not by rewriting its original age.
        // Live references can point to nodes older than their own publication
        // (notably a paid-only settlement of an old pinned checkpoint).
        let mut statement=self.connection.prepare("WITH RECURSIVE ancestry(key) AS (
            SELECT json_extract(CAST(data AS TEXT),'$.history_frontier') FROM records WHERE kind='snapshots' AND (at>?2 OR owner IN (SELECT id FROM pins))
            UNION SELECT key FROM records WHERE kind IN ('tips','reviews','dispatches') AND (at>?2 OR owner IN (SELECT id FROM pins))
            UNION SELECT json_extract(CAST(data AS TEXT),'$.frontier') FROM records WHERE kind='transcripts' AND (at>?2 OR owner IN (SELECT id FROM pins))
            UNION SELECT key FROM publication_roots
            UNION SELECT json_extract(CAST(r.data AS TEXT),'$.parent') FROM records r JOIN ancestry a ON r.key=a.key WHERE r.kind='nodes')
            SELECT key,length(data) FROM records WHERE kind=?1 AND at<=?2 AND (?1 IN ('accounting','accounted') OR owner NOT IN (SELECT id FROM pins)) AND (?1!='nodes' OR key NOT IN (SELECT key FROM ancestry WHERE key IS NOT NULL)) ORDER BY at,key LIMIT 8").map_err(error)?;
        let entries = statement
            .query_map(params![kind, cutoff], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, u64>(1)?))
            })
            .map_err(error)?
            .collect::<Result<Vec<_>, _>>()
            .map_err(error)?;
        let mut keys = Vec::new();
        for (key, bytes) in entries {
            let charge = write_charge(bytes);
            if charge > *budget {
                break;
            }
            self.charge(bytes)?;
            self.connection
                .execute(
                    "DELETE FROM records WHERE kind=?1 AND key=?2",
                    params![kind, key],
                )
                .map_err(error)?;
            *budget -= charge;
            keys.push(key);
        }
        Ok(keys)
    }
    fn collect(&self, budget: &mut u64) -> std::io::Result<bool> {
        self.connection
            .execute_batch("CREATE TEMP TABLE IF NOT EXISTS pins(id TEXT PRIMARY KEY) WITHOUT ROWID; DELETE FROM pins;
                CREATE TEMP TABLE IF NOT EXISTS publication_roots(key TEXT PRIMARY KEY) WITHOUT ROWID; DELETE FROM publication_roots;")
            .map_err(error)?;
        for id in &self.pins {
            self.connection
                .execute("INSERT INTO pins VALUES(?1)", [id])
                .map_err(error)?;
        }
        for key in self.path_roots.borrow().iter() {
            self.connection
                .execute("INSERT INTO publication_roots VALUES(?1)", [key])
                .map_err(error)?;
        }
        let mut changed = false;
        if let Some(cutoff) = self.at.checked_sub(self.policy.age) {
            *self.retired.borrow_mut() = self.expire("snapshots", cutoff, budget)?;
            changed |= !self.retired.borrow().is_empty();
            for kind in ["tips", "transcripts", "reviews", "dispatches", "nodes"] {
                changed |= !self.expire(kind, cutoff, budget)?.is_empty();
            }
        }
        if let Some(cutoff) = self.at.checked_sub(self.policy.accounting_age) {
            changed |= !self.expire("accounting", cutoff, budget)?.is_empty();
            changed |= !self.expire("accounted", cutoff, budget)?.is_empty();
        }
        Ok(changed)
    }
    fn maintain(&self) -> std::io::Result<bool> {
        let allowance = maintenance_reserve(self.physical_record_bound, self.policy.disk_limit);
        let reserved = self.reserved_bytes.get();
        // Spend maintenance's bounded allowance. Restore it on every exit;
        // there are no separate per-inference future receipt promises.
        self.reserved_bytes.set(reserved.saturating_sub(allowance));
        let result = (|| {
            self.start()?;
            let mut budget = allowance.saturating_sub(65536 + write_charge(0));
            let changed = self.collect(&mut budget)?;
            self.finish()?;
            // Without TRUNCATE a checkpoint merely recycles the WAL. Vacuum
            // reclaims a bounded number of freelist pages; active read views
            // may defer reclamation, never force eviction or exceed admission.
            self.connection
                .busy_timeout(Duration::ZERO)
                .map_err(error)?;
            // This pragma yields one row per reclaimed page. execute_batch
            // steps once, so it would reclaim only one page despite the bound.
            let mut vacuum = self
                .connection
                .prepare("PRAGMA incremental_vacuum(8)")
                .map_err(error)?;
            let mut rows = vacuum.query([]).map_err(error)?;
            while rows.next().map_err(error)?.is_some() {}
            drop(rows);
            drop(vacuum);
            self.connection
                .execute_batch("PRAGMA wal_checkpoint(TRUNCATE);")
                .map_err(error)?;
            Ok(changed)
        })();
        self.reserved_bytes.set(reserved);
        self.connection
            .busy_timeout(Duration::from_secs(5))
            .map_err(error)?;
        result
    }
    pub(super) fn begin_settlement(&self, _owner: &str) -> std::io::Result<()> {
        // Numeric-only publication has the same actual-write limits. There is
        // no reserved future accounting capacity and no ancestry maintenance.
        self.settlement.set(true);
        Ok(())
    }
    fn start(&self) -> std::io::Result<()> {
        self.projected_bytes
            .set(disk_bytes(&self.policy.directory, 0)?.saturating_add(65536));
        self.charge(0)?;
        self.connection
            .execute_batch("BEGIN IMMEDIATE")
            .map_err(error)
    }
    pub(super) fn begin(&self) -> std::io::Result<()> {
        self.maintain().map(|_| ())
    }
    pub(super) fn commit(&self) -> std::io::Result<()> {
        if self.publish_record_bound {
            self.put(
                "metadata",
                "physical_record_bound",
                &self.physical_record_bound,
                0,
                "",
            )?;
        }
        let demand = self
            .pending
            .borrow()
            .values()
            .fold(65536u64.saturating_add(write_charge(0)), |sum, record| {
                sum.saturating_add(write_charge(record.bytes.len() as u64))
            })
            .saturating_add(
                write_charge(0).saturating_mul(self.replaced_tips.borrow().len() as u64),
            );
        // Admission is about this complete publication, not just a pin or an
        // empty transaction. Maintenance never spends another owner's promise.
        // Bound each call to eight batches (64 vacuum pages, eight row batches
        // per kind); continued pressure returns backpressure, not unbounded GC.
        for pass in 0..=8 {
            let physical = disk_bytes(&self.policy.directory, 0)?;
            if physical
                .saturating_add(demand)
                .saturating_add(self.reserved_bytes.get())
                <= self.policy.disk_limit
            {
                break;
            }
            if self.settlement.get() || pass == 8 {
                return Err(full());
            }
            let changed = self.maintain()?;
            if !changed && disk_bytes(&self.policy.directory, 0)? >= physical {
                return Err(full());
            }
        }
        self.start()?;
        for owner in self.replaced_tips.borrow().iter() {
            self.charge(0)?;
            self.connection
                .execute(
                    "DELETE FROM records WHERE kind='tips' AND owner=?1",
                    [owner],
                )
                .map_err(error)?;
        }
        for ((kind, key), record) in self.pending.borrow().iter() {
            self.charge(record.bytes.len() as u64)?;
            self.connection.execute("INSERT INTO records VALUES(?1,?2,?3,?4,?5) ON CONFLICT(kind,key) DO UPDATE SET data=excluded.data,at=excluded.at,owner=excluded.owner",
                params![kind,key,record.bytes,record.at,record.owner]).map_err(error)?;
        }
        self.finish()
    }
    fn finish(&self) -> std::io::Result<()> {
        self.connection.execute_batch("COMMIT").map_err(error)?;
        for id in self.retired.take() {
            if id.len() == 64 && id.bytes().all(|b| b.is_ascii_hexdigit()) {
                let _ = std::fs::remove_file(self.policy.directory.join(format!("{id}.json")));
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod initialization_admission_tests {
    use super::*;

    #[cfg(any(target_os = "linux", target_os = "android"))]
    #[test]
    fn main_file_lock_probe_child() {
        use std::os::fd::AsRawFd;
        let Some(path) = std::env::var_os("CARRY_TEST_MAIN_LOCK_PATH") else {
            return;
        };
        // Only the separate probe process opens a raw descriptor. Doing this in
        // the owner would itself release the very SQLite locks being graded.
        let file = File::open(path).unwrap();
        // SAFETY: zero is valid for every field of the platform's libc flock.
        let mut lock: libc::flock = unsafe { std::mem::zeroed() };
        lock.l_type = libc::F_WRLCK as _;
        lock.l_whence = libc::SEEK_SET as _;
        lock.l_start = 0;
        lock.l_len = 0;
        // SAFETY: live descriptor and correctly sized/aligned writable flock.
        assert_eq!(
            unsafe { libc::fcntl(file.as_raw_fd(), libc::F_GETLK, &mut lock) },
            0
        );
        let expected: libc::pid_t = std::env::var("CARRY_TEST_MAIN_LOCK_PID")
            .unwrap()
            .parse()
            .unwrap();
        eprintln!(
            "main-file-lock: type={} pid={} expected={expected}",
            lock.l_type, lock.l_pid
        );
        assert_ne!(
            lock.l_type,
            libc::F_UNLCK as libc::c_short,
            "live Store lost its main-file lock"
        );
        assert_eq!(
            lock.l_pid, expected,
            "lock must belong to the live Store owner"
        );
    }

    #[cfg(any(target_os = "linux", target_os = "android"))]
    #[test]
    fn store_open_and_drop_preserve_another_connections_main_file_lock() {
        let directory = tempfile::tempdir().unwrap();
        let mut config = <ProxyCli as clap::Parser>::parse_from(["carry"]);
        config.state_dir = directory.path().to_owned();
        let service = Service {
            config,
            catalog: Arc::new(tokio::sync::OnceCell::new()),
            phase_sink: logging::PhaseSink::new(),
            _directory_lock: Arc::new(private_file(&directory.path().join(".lock"), true).unwrap()),
            client: reqwest::Client::new(),
            upstream_key: None,
            classifier_key: None,
            auth_token: None,
            locks: Arc::new(Mutex::new(HashMap::new())),
            background_reviews: Arc::new(Mutex::new(HashSet::new())),
            text_quantities: Default::default(),
            dashboard_cache: Default::default(),
            lock_waits: Arc::new(std::sync::Mutex::new(None)),
        };
        let owner = Store::open(&service, HashSet::new(), true).unwrap();
        owner
            .connection
            .execute_batch("BEGIN; SELECT count(*) FROM records;")
            .unwrap();
        let probe = |phase| {
            eprintln!("main-file-lock phase={phase}");
            let mut child = std::process::Command::new(std::env::current_exe().unwrap())
                .args(["--exact", "proxy::history::storage::initialization_admission_tests::main_file_lock_probe_child", "--nocapture"])
                .env("CARRY_TEST_MAIN_LOCK_PATH", directory.path().join("history.index"))
                .env("CARRY_TEST_MAIN_LOCK_PID", std::process::id().to_string())
                .spawn().unwrap();
            let deadline = std::time::Instant::now() + Duration::from_secs(10);
            while child.try_wait().unwrap().is_none() {
                if std::time::Instant::now() >= deadline {
                    child.kill().unwrap();
                    child.wait().unwrap();
                    panic!("main-file lock probe deadline: {phase}");
                }
                std::thread::sleep(Duration::from_millis(10));
            }
            assert!(
                child.wait().unwrap().success(),
                "main-file lock survival: {phase}"
            );
        };
        probe("before second Store");
        for write in [false, true] {
            let other = Store::open(&service, HashSet::new(), write).unwrap();
            probe("second Store open");
            drop(other);
            probe("second Store dropped");
        }
        let count: i64 = owner
            .connection
            .query_row("SELECT count(*) FROM records", [], |row| row.get(0))
            .unwrap();
        assert_eq!(count, 0);
        owner.connection.execute_batch("ROLLBACK").unwrap();
    }

    #[test]
    fn physical_header_damage_probe_child() {
        let Some(root) = std::env::var_os("CARRY_TEST_HEADER_ROOT") else {
            return;
        };
        let root = PathBuf::from(root);
        let frozen = root.join("frozen");
        if let Ok(length) = std::env::var("CARRY_TEST_HEADER_DAMAGE") {
            let length: usize = length.parse().unwrap();
            let bytes = if length < 16 {
                b"SQLite format 3\0"[..length].to_vec()
            } else {
                vec![b'x'; length]
            };
            std::fs::write(root.join("history.index"), bytes).unwrap();
            std::fs::create_dir(&frozen).unwrap();
            for entry in std::fs::read_dir(&root).unwrap() {
                let entry = entry.unwrap();
                if entry.file_type().unwrap().is_file() {
                    std::fs::copy(entry.path(), frozen.join(entry.file_name())).unwrap();
                }
            }
            assert!(frozen.join("history.index-wal").metadata().unwrap().len() > 0);
        } else {
            let files = |path| {
                std::fs::read_dir(path)
                    .unwrap()
                    .map(|e| e.unwrap())
                    .filter(|e| e.file_type().unwrap().is_file())
                    .map(|e| (e.file_name(), std::fs::read(e.path()).unwrap()))
                    .collect::<BTreeMap<_, _>>()
            };
            assert_eq!(
                files(&root),
                files(&frozen),
                "rejected open changed physical authority or retained WAL/SHM"
            );
        }
    }

    fn run_header_probe(root: &Path, damage: Option<usize>) {
        let mut command = std::process::Command::new(std::env::current_exe().unwrap());
        command.args(["--exact", "proxy::history::storage::initialization_admission_tests::physical_header_damage_probe_child", "--nocapture"])
            .env("CARRY_TEST_HEADER_ROOT", root);
        if let Some(length) = damage {
            command.env("CARRY_TEST_HEADER_DAMAGE", length.to_string());
        } else {
            command.env_remove("CARRY_TEST_HEADER_DAMAGE");
        }
        let mut child = command.spawn().unwrap();
        let deadline = std::time::Instant::now() + Duration::from_secs(10);
        while child.try_wait().unwrap().is_none() {
            if std::time::Instant::now() >= deadline {
                child.kill().unwrap();
                child.wait().unwrap();
                panic!("physical header probe deadline");
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        assert!(child.wait().unwrap().success());
    }

    #[test]
    fn damaged_physical_main_with_retained_wal_is_rejected_without_any_rewrite() {
        for length in [0, 1, 15, 16, 4096] {
            for write in [false, true] {
                let directory = tempfile::tempdir().unwrap();
                let policy = Policy::fixture(directory.path());
                let owner = Store::open_policy(&policy, HashSet::new(), true).unwrap();
                owner
                    .connection
                    .execute_batch("BEGIN; SELECT count(*) FROM records;")
                    .unwrap();
                // External damage/snapshot comparison must not raw-open/close
                // the main inode in this process, where SQLite locks are live.
                run_header_probe(directory.path(), Some(length));
                let error = Store::open_policy(&policy, HashSet::new(), write)
                    .err()
                    .expect("physical damage cannot be hidden by a retained valid WAL");
                assert_eq!(
                    error.kind(),
                    std::io::ErrorKind::InvalidData,
                    "length={length} write={write}: {error}"
                );
                run_header_probe(directory.path(), None);
                owner.connection.execute_batch("ROLLBACK").unwrap();
            }
        }
    }

    #[test]
    fn existing_short_headers_are_invalid_authority_without_rewriting() {
        for len in 0..16 {
            for write in [false, true] {
                let directory = tempfile::tempdir().unwrap();
                let path = directory.path().join("history.index");
                let original = &b"SQLite format 3\0"[..len];
                std::fs::write(&path, original).unwrap();
                let error =
                    Store::open_policy(&Policy::fixture(directory.path()), HashSet::new(), write)
                        .err()
                        .expect("existing incomplete authority must be rejected");
                assert_eq!(std::fs::read(&path).unwrap(), original);
                assert_eq!(
                    error.kind(),
                    std::io::ErrorKind::InvalidData,
                    "len={len} write={write}: {error}"
                );
            }
        }
    }

    #[test]
    fn missing_read_and_initialized_empty_wal_reopen_remain_valid() {
        let directory = tempfile::tempdir().unwrap();
        let policy = Policy::fixture(directory.path());
        let path = directory.path().join("history.index");
        drop(Store::open_policy(&policy, HashSet::new(), false).unwrap());
        assert!(
            !path.exists(),
            "a missing-store read must not create authority"
        );
        let writer = Store::open_policy(&policy, HashSet::new(), true).unwrap();
        let version: i64 = writer
            .connection
            .pragma_query_value(None, "user_version", |row| row.get(0))
            .unwrap();
        assert_eq!(version, 1);
        assert!(directory.path().join("history.index-wal").exists());
        let frozen = std::fs::read(&path).unwrap();
        let reader = Store::open_policy(&policy, HashSet::new(), false).unwrap();
        assert!(
            reader
                .get::<Value>("snapshots", "absent")
                .unwrap()
                .is_none()
        );
        assert_eq!(std::fs::read(&path).unwrap(), frozen);
        drop(reader);
        drop(writer);
        let frozen = std::fs::read(&path).unwrap();
        drop(Store::open_policy(&policy, HashSet::new(), false).unwrap());
        assert_eq!(std::fs::read(&path).unwrap(), frozen);
    }

    #[test]
    fn fresh_schema_refuses_before_crossing_physical_capacity() {
        let directory = tempfile::tempdir().unwrap();
        let mut policy = Policy::fixture(directory.path());
        policy.max_record = 8192;
        policy.disk_limit = 2 * 1024 * 1024;
        let path = directory.path().join("history.index");
        let occupied = disk_bytes(directory.path(), 0).unwrap();
        File::create(directory.path().join("unrelated-retained-evidence"))
            .unwrap()
            .set_len(policy.disk_limit - occupied - 4096)
            .unwrap();
        let before = disk_bytes(directory.path(), 0).unwrap();
        assert_eq!(before, policy.disk_limit - 4096);
        // Observe the connected WAL/SHM footprint, not only the closed store.
        let opened = Store::open_policy(&policy, HashSet::new(), true);
        let connected_bytes = disk_bytes(directory.path(), 0).unwrap();
        assert!(
            opened.is_err() && connected_bytes <= policy.disk_limit,
            "schema creation must refuse before physical capacity: before={before} connected={connected_bytes} cap={} opened={}",
            policy.disk_limit,
            opened.is_ok()
        );
        assert!(!path.exists(), "refused schema must not publish authority");
    }

    #[test]
    fn admitted_schema_reopens_without_rewriting_authority() {
        let directory = tempfile::tempdir().unwrap();
        let mut policy = Policy::fixture(directory.path());
        policy.max_record = 8192;
        policy.disk_limit = 2 * 1024 * 1024;
        let path = directory.path().join("history.index");
        let store = Store::open_policy(&policy, HashSet::new(), true).unwrap();
        let pages: u64 = store
            .connection
            .pragma_query_value(None, "page_count", |row| row.get(0))
            .unwrap();
        assert!(pages <= 16);
        let configured_pages: u64 = store
            .connection
            .pragma_query_value(None, "max_page_count", |row| row.get(0))
            .unwrap();
        assert_eq!(configured_pages, policy.disk_limit / 4096);
        assert!(disk_bytes(directory.path(), 0).unwrap() <= write_charge(16 * 4096));
        assert!(store.get::<Value>("snapshots", "absent").unwrap().is_none());
        drop(store);
        let frozen = std::fs::read(&path).unwrap();
        let reopened = Store::open_policy(&policy, HashSet::new(), false).unwrap();
        assert!(
            reopened
                .get::<Value>("snapshots", "absent")
                .unwrap()
                .is_none()
        );
        drop(reopened);
        assert_eq!(std::fs::read(&path).unwrap(), frozen);
    }
}
