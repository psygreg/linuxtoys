use gdk::prelude::*;
use gdk_pixbuf::Pixbuf;
use glib::translate::{from_glib_none, ToGlibPtr};
use gtk::prelude::*;
use std::cell::{Cell, RefCell};
use std::collections::{hash_map::DefaultHasher, HashMap, HashSet, VecDeque};
use std::ffi::{c_char, CStr};
use std::fs;
use std::rc::Rc;
use std::hash::{Hash, Hasher};
use std::io::{Read, Write};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{mpsc, Arc, Condvar, Mutex, OnceLock};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

#[derive(Clone, Hash, Eq, PartialEq)]
struct PixbufKey {
    path: String,
    mtime_ns: u128,
    len: u64,
    width: i32,
    height: i32,
}

struct BoundedPixbufCache {
    entries: HashMap<PixbufKey, Pixbuf>,
    order: VecDeque<PixbufKey>,
    bytes: usize,
    limit_bytes: usize,
    limit_entries: usize,
}

impl BoundedPixbufCache {
    fn new(limit_bytes: usize, limit_entries: usize) -> Self {
        Self {
            entries: HashMap::new(),
            order: VecDeque::new(),
            bytes: 0,
            limit_bytes,
            limit_entries,
        }
    }

    fn touch(&mut self, key: &PixbufKey) {
        if let Some(index) = self.order.iter().position(|entry| entry == key) {
            self.order.remove(index);
        }
        self.order.push_back(key.clone());
    }

    fn get(&mut self, key: &PixbufKey) -> Option<Pixbuf> {
        let pixbuf = self.entries.get(key).cloned()?;
        self.touch(key);
        Some(pixbuf)
    }

    fn insert(&mut self, key: PixbufKey, pixbuf: Pixbuf) {
        let bytes = pixbuf_bytes(&pixbuf);
        // Never let one oversized frame pin the whole budget; it remains owned
        // by its widget/slide and is released as soon as that view goes away.
        if bytes == 0 || bytes > self.limit_bytes / 2 {
            return;
        }
        if let Some(previous) = self.entries.remove(&key) {
            self.bytes = self.bytes.saturating_sub(pixbuf_bytes(&previous));
        }
        while self.bytes.saturating_add(bytes) > self.limit_bytes
            || self.entries.len() >= self.limit_entries
        {
            let Some(oldest) = self.order.pop_front() else {
                break;
            };
            if let Some(previous) = self.entries.remove(&oldest) {
                self.bytes = self.bytes.saturating_sub(pixbuf_bytes(&previous));
            }
        }
        self.bytes = self.bytes.saturating_add(bytes);
        self.touch(&key);
        self.entries.insert(key, pixbuf);
    }
}

fn pixbuf_bytes(pixbuf: &Pixbuf) -> usize {
    let stride = pixbuf.rowstride().max(0) as usize;
    let height = pixbuf.height().max(0) as usize;
    stride.saturating_mul(height)
}

thread_local! {
    static PIXBUF_CACHE: RefCell<BoundedPixbufCache> =
        RefCell::new(BoundedPixbufCache::new(PIXBUF_CACHE_BYTES, PIXBUF_CACHE_LIMIT));
    static WATERMARK_CACHE: RefCell<BoundedPixbufCache> =
        RefCell::new(BoundedPixbufCache::new(WATERMARK_CACHE_BYTES, WATERMARK_CACHE_LIMIT));
    static RATING_CSS_PROVIDER: RefCell<Option<gtk::CssProvider>> = RefCell::new(None);
}

// Decoded RGBA pixbufs are much larger than the compressed files on disk.
// Bound both caches by bytes so browsing large catalogs cannot accumulate
// hundreds of megabytes of hidden screenshot/watermark allocations.
const PIXBUF_CACHE_BYTES: usize = 24 * 1024 * 1024;
const PIXBUF_CACHE_LIMIT: usize = 256;
const WATERMARK_CACHE_BYTES: usize = 16 * 1024 * 1024;
const WATERMARK_CACHE_LIMIT: usize = 96;

fn cstr(ptr: *const c_char) -> String {
    if ptr.is_null() {
        return String::new();
    }
    unsafe { CStr::from_ptr(ptr) }
        .to_string_lossy()
        .into_owned()
}

fn pixbuf_cache_key(path: &str, width: i32, height: i32) -> Option<PixbufKey> {
    if path.is_empty() {
        return None;
    }
    let meta = fs::metadata(path).ok()?;
    let mtime_ns = meta
        .modified()
        .ok()?
        .duration_since(std::time::UNIX_EPOCH)
        .ok()?
        .as_nanos();
    Some(PixbufKey {
        path: path.to_owned(),
        mtime_ns,
        len: meta.len(),
        width,
        height,
    })
}

fn load_scaled_uncached(path: &str, width: i32, height: i32) -> Option<Pixbuf> {
    Pixbuf::from_file_at_scale(path, width, height, true).ok()
}

fn cached_scaled(path: &str, width: i32, height: i32) -> Option<Pixbuf> {
    let key = pixbuf_cache_key(path, width, height)?;
    PIXBUF_CACHE.with(|cache| cache.borrow_mut().get(&key))
}

fn store_scaled(path: &str, width: i32, height: i32, pixbuf: &Pixbuf) {
    if let Some(key) = pixbuf_cache_key(path, width, height) {
        PIXBUF_CACHE.with(|cache| {
            cache.borrow_mut().insert(key, pixbuf.clone());
        });
    }
}

fn load_scaled(path: &str, width: i32, height: i32) -> Option<Pixbuf> {
    if let Some(pixbuf) = cached_scaled(path, width, height) {
        return Some(pixbuf);
    }
    let pixbuf = load_scaled_uncached(path, width, height)?;
    store_scaled(path, width, height, &pixbuf);
    Some(pixbuf)
}

// App-page screenshots are decoded at display size and cached in a separate
// bounded LRU. A screenshot is ~760x430 RGBA (~1.3 MB); keeping a handful of
// recent decoded frames makes reopening a page instant without pinning the
// whole browsing history in memory.
const SCREENSHOT_PIXBUF_CACHE_BYTES: usize = 16 * 1024 * 1024;
const SCREENSHOT_PIXBUF_CACHE_LIMIT: usize = 16;

thread_local! {
    static SCREENSHOT_PIXBUF_CACHE: RefCell<BoundedPixbufCache> =
        RefCell::new(BoundedPixbufCache::new(
            SCREENSHOT_PIXBUF_CACHE_BYTES,
            SCREENSHOT_PIXBUF_CACHE_LIMIT,
        ));
}

fn store_screenshot_scaled(
    path: &str,
    width: i32,
    height: i32,
    pixbuf: &Pixbuf,
) {
    if let Some(key) = pixbuf_cache_key(path, width, height) {
        SCREENSHOT_PIXBUF_CACHE.with(|cache| {
            cache.borrow_mut().insert(key, pixbuf.clone());
        });
    }
}

fn cached_screenshot_scaled(path: &str, width: i32, height: i32) -> Option<Pixbuf> {
    let key = pixbuf_cache_key(path, width, height)?;
    SCREENSHOT_PIXBUF_CACHE.with(|cache| cache.borrow_mut().get(&key))
}

const REMOTE_ICON_LIMIT: u64 = 4 * 1024 * 1024;
const REMOTE_SCREENSHOT_LIMIT: u64 = 12 * 1024 * 1024;
const FETCH_WORKER_COUNT: usize = 4;
const FETCH_QUEUE_CAPACITY: usize = 32;
const REMOTE_POLL_INTERVAL_MS: u64 = 75;
const SCREENSHOT_CACHE_MAX_FILES: usize = 256;
const SCREENSHOT_CACHE_MAX_BYTES: u64 = 256 * 1024 * 1024;
const SCREENSHOT_CACHE_TTL: Duration = Duration::from_secs(30 * 24 * 60 * 60);

#[derive(Clone, Copy, Eq, PartialEq)]
enum RemoteSourceKind {
    Icon,
    Screenshot,
}

impl RemoteSourceKind {
    fn byte_limit(self) -> u64 {
        match self {
            RemoteSourceKind::Icon => REMOTE_ICON_LIMIT,
            RemoteSourceKind::Screenshot => REMOTE_SCREENSHOT_LIMIT,
        }
    }
}

struct RemoteFetchJob {
    id: u64,
    source: String,
    target: PathBuf,
    kind: RemoteSourceKind,
}

struct RemoteFetchResult {
    id: u64,
    source: String,
    target: PathBuf,
    success: bool,
}

struct RemoteJobQueue {
    pending: Mutex<VecDeque<RemoteFetchJob>>,
    ready: Condvar,
}

struct RemoteFetchPool {
    jobs: Arc<RemoteJobQueue>,
    results: Mutex<mpsc::Receiver<RemoteFetchResult>>,
    // Keep the workers alive for the process lifetime; the pool is lazy.
    _workers: Vec<std::thread::JoinHandle<()>>,
}

static REMOTE_FETCH_POOL: OnceLock<RemoteFetchPool> = OnceLock::new();
static NEXT_REMOTE_FETCH_ID: AtomicU64 = AtomicU64::new(1);
static NEXT_REMOTE_BINDING_TOKEN: AtomicU64 = AtomicU64::new(1);
static REMOTE_POLL_SCHEDULED: AtomicBool = AtomicBool::new(false);

fn remote_fetch_pool() -> &'static RemoteFetchPool {
    REMOTE_FETCH_POOL.get_or_init(|| {
        let jobs = Arc::new(RemoteJobQueue {
            pending: Mutex::new(VecDeque::new()),
            ready: Condvar::new(),
        });
        let (result_tx, results) = mpsc::channel();
        let mut workers = Vec::with_capacity(FETCH_WORKER_COUNT);
        for _ in 0..FETCH_WORKER_COUNT {
            let queue = Arc::clone(&jobs);
            let sender = result_tx.clone();
            workers.push(
                std::thread::Builder::new()
                    .name("linuxtoys-image-fetch".to_string())
                    .spawn(move || run_remote_fetch_worker(queue, sender))
                    .expect("failed to start LinuxToys image fetch worker"),
            );
        }
        RemoteFetchPool {
            jobs,
            results: Mutex::new(results),
            _workers: workers,
        }
    })
}

fn prune_screenshot_cache(keep: &Path) {
    let directory = remote_screenshot_cache_dir();
    let Ok(entries) = fs::read_dir(&directory) else {
        return;
    };
    let now = SystemTime::now();
    let mut files: Vec<(PathBuf, u64, SystemTime)> = Vec::new();
    let mut total_bytes = 0u64;
    for entry in entries.flatten() {
        let path = entry.path();
        let Ok(metadata) = entry.metadata() else {
            continue;
        };
        if !metadata.is_file() {
            continue;
        }
        let len = metadata.len();
        let modified = metadata.modified().unwrap_or(UNIX_EPOCH);
        total_bytes = total_bytes.saturating_add(len);
        files.push((path, len, modified));
    }
    let mut count = files.len();
    files.sort_by_key(|(_, _, modified)| *modified);
    for (path, len, modified) in files {
        let expired = now
            .duration_since(modified)
            .is_ok_and(|age| age > SCREENSHOT_CACHE_TTL);
        let over_limit = count > SCREENSHOT_CACHE_MAX_FILES
            || total_bytes > SCREENSHOT_CACHE_MAX_BYTES;
        if path == keep || (!expired && !over_limit) {
            continue;
        }
        if fs::remove_file(&path).is_ok() {
            count = count.saturating_sub(1);
            total_bytes = total_bytes.saturating_sub(len);
        }
    }
}

fn run_remote_fetch_worker(queue: Arc<RemoteJobQueue>, sender: mpsc::Sender<RemoteFetchResult>) {
    loop {
        let job = {
            let mut pending = queue
                .pending
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            while pending.is_empty() {
                pending = queue
                    .ready
                    .wait(pending)
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
            }
            pending.pop_front()
        };
        let Some(job) = job else {
            continue;
        };
        let success = (|| -> Result<(), String> {
            let data = fetch_remote_data(&job.source, job.kind)?;
            if let Some(parent) = job.target.parent() {
                fs::create_dir_all(parent).map_err(|error| error.to_string())?;
            }
            atomic_write_file(&job.target, &data, "tmp")?;
            if job.kind == RemoteSourceKind::Screenshot {
                prune_screenshot_cache(&job.target);
            }
            Ok(())
        })()
        .is_ok();
        let _ = sender.send(RemoteFetchResult {
            id: job.id,
            source: job.source,
            target: job.target,
            success,
        });
    }
}

struct RemoteBinding {
    source: String,
    token: u64,
    target: PathBuf,
    width: i32,
    height: i32,
    kind: RemoteSourceKind,
    job_id: Option<u64>,
    image: glib::WeakRef<gtk::Image>,
    spinner: Option<glib::WeakRef<gtk::Widget>>,
}

struct PendingRemoteFetch {
    id: u64,
    waiters: Vec<(usize, u64)>,
}

thread_local! {
    static REMOTE_IMAGE_BINDINGS: RefCell<HashMap<usize, RemoteBinding>> =
        RefCell::new(HashMap::new());
    static PENDING_REMOTE_FETCHES: RefCell<HashMap<PathBuf, PendingRemoteFetch>> =
        RefCell::new(HashMap::new());
    static REMOTE_DESTROY_WATCHED: RefCell<HashSet<usize>> = RefCell::new(HashSet::new());
}

fn is_remote_url(value: &str) -> bool {
    value.starts_with("https://") || value.starts_with("http://")
}

fn is_remote_image(value: &str) -> bool {
    is_remote_url(value) || value.starts_with("/v2/")
}

fn remote_cache_dir(subdir: &str) -> PathBuf {
    if let Some(cache) = std::env::var_os("XDG_CACHE_HOME").filter(|v| !v.is_empty()) {
        return PathBuf::from(cache).join(format!("linuxtoys/{subdir}"));
    }
    if let Some(home) = std::env::var_os("HOME").filter(|v| !v.is_empty()) {
        return PathBuf::from(home).join(format!(".cache/linuxtoys/{subdir}"));
    }
    std::env::temp_dir().join(format!("linuxtoys/{subdir}"))
}

fn remote_icon_cache_dir() -> PathBuf {
    remote_cache_dir("appstream/icons")
}

fn remote_screenshot_cache_dir() -> PathBuf {
    remote_cache_dir("appstream/screenshots")
}

fn remote_icon_path(source: &str) -> PathBuf {
    let mut hasher = DefaultHasher::new();
    source.hash(&mut hasher);
    remote_icon_cache_dir().join(format!("{:016x}.img", hasher.finish()))
}

fn screenshot_cache_path(source: &str) -> Option<PathBuf> {
    let mut checksum = glib::Checksum::new(glib::ChecksumType::Sha256)?;
    checksum.update(source.as_bytes());
    let digest = checksum.string()?;
    Some(remote_screenshot_cache_dir().join(digest.to_string()))
}

fn fetch_http_data(source: &str, kind: RemoteSourceKind) -> Result<Vec<u8>, String> {
    let limit = kind.byte_limit();
    let response = ureq::get(source)
        .set("User-Agent", "LinuxToys AppStream")
        .timeout(Duration::from_secs(20))
        .call()
        .map_err(|error| error.to_string())?;
    let mut reader = response.into_reader().take(limit + 1);
    let mut data = Vec::new();
    reader
        .read_to_end(&mut data)
        .map_err(|error| error.to_string())?;
    if data.is_empty() || data.len() as u64 > limit {
        return Err("remote image is empty or exceeds size limit".to_string());
    }
    Ok(data)
}

fn fetch_snapd_data(source: &str, limit: u64) -> Result<Vec<u8>, String> {
    let mut stream = UnixStream::connect("/run/snapd.socket").map_err(|error| error.to_string())?;
    stream.set_read_timeout(Some(Duration::from_secs(20))).ok();
    stream.set_write_timeout(Some(Duration::from_secs(20))).ok();
    write!(
        stream,
        "GET {} HTTP/1.1\r\nHost: localhost\r\nAccept: */*\r\nConnection: close\r\n\r\n",
        source
    )
    .map_err(|error| error.to_string())?;

    let mut response = Vec::new();
    stream
        .read_to_end(&mut response)
        .map_err(|error| error.to_string())?;
    let header_end = response
        .windows(4)
        .position(|window| window == b"\r\n\r\n")
        .ok_or_else(|| "invalid snapd image response".to_string())?;
    let header = std::str::from_utf8(&response[..header_end]).map_err(|error| error.to_string())?;
    let status = header.lines().next().unwrap_or_default();
    if !status.contains(" 200 ") {
        return Err(format!("snapd image request failed: {status}"));
    }
    let data = response[(header_end + 4)..].to_vec();
    if data.is_empty() || data.len() as u64 > limit {
        return Err("snapd image is empty or exceeds size limit".to_string());
    }
    Ok(data)
}

fn fetch_remote_data(source: &str, kind: RemoteSourceKind) -> Result<Vec<u8>, String> {
    if is_remote_url(source) {
        fetch_http_data(source, kind)
    } else if kind == RemoteSourceKind::Icon && source.starts_with("/v2/") {
        fetch_snapd_data(source, kind.byte_limit())
    } else {
        Err("unsupported remote image source".to_string())
    }
}

fn apply_image_pixbuf(image: &gtk::Image, pixbuf: &Pixbuf) {
    if let Some(frame_key) = screenshot_frame_key_for_image(image) {
        apply_screenshot_pixbuf(frame_key, Some(pixbuf.clone()));
        return;
    }
    image.set_from_pixbuf(Some(pixbuf));
}

fn stop_and_hide_spinner(spinner: &Option<glib::WeakRef<gtk::Widget>>) {
    if let Some(spinner) = spinner.as_ref().and_then(|weak| weak.upgrade()) {
        if let Ok(spin) = spinner.clone().downcast::<gtk::Spinner>() {
            spin.stop();
        }
        spinner.set_no_show_all(true);
        spinner.hide();
    }
}

fn clear_remote_binding(key: usize) {
    REMOTE_IMAGE_BINDINGS.with(|bindings| {
        bindings.borrow_mut().remove(&key);
    });
    PENDING_REMOTE_FETCHES.with(|fetches| {
        let mut fetches = fetches.borrow_mut();
        fetches.retain(|_, fetch| {
            fetch.waiters.retain(|(waiter, _)| *waiter != key);
            !fetch.waiters.is_empty()
        });
    });
}

fn watch_remote_destroy(key: usize, image: &gtk::Image) {
    let should_connect = REMOTE_DESTROY_WATCHED.with(|watched| watched.borrow_mut().insert(key));
    if !should_connect {
        return;
    }
    image.connect_destroy(move |_| {
        clear_remote_binding(key);
        REMOTE_DESTROY_WATCHED.with(|watched| {
            watched.borrow_mut().remove(&key);
        });
    });
}

fn bind_remote_image_impl(
    image: &gtk::Image,
    source: &str,
    width: i32,
    height: i32,
    kind: RemoteSourceKind,
    spinner: Option<glib::WeakRef<gtk::Widget>>,
) -> bool {
    let target = if kind == RemoteSourceKind::Screenshot {
        match screenshot_cache_path(source) {
            Some(target) => target,
            None => {
                stop_and_hide_spinner(&spinner);
                return false;
            }
        }
    } else {
        remote_icon_path(source)
    };
    let key = widget_key(image);
    clear_remote_binding(key);
    watch_remote_destroy(key, image);

    let token = NEXT_REMOTE_BINDING_TOKEN.fetch_add(1, Ordering::Relaxed);
    REMOTE_IMAGE_BINDINGS.with(|bindings| {
        bindings.borrow_mut().insert(
            key,
            RemoteBinding {
                source: source.to_string(),
                token,
                target: target.clone(),
                width,
                height,
                kind,
                job_id: None,
                image: image.downgrade(),
                spinner: spinner.clone(),
            },
        );
    });

    if target.is_file() {
        // Screenshot slides own their displayed pixbuf; keeping another strong
        // reference in the global icon cache would pin every visited app page.
        let cached_target = target.to_string_lossy();
        let pixbuf = if kind == RemoteSourceKind::Screenshot {
            load_scaled_uncached(cached_target.as_ref(), width, height)
        } else {
            load_scaled(cached_target.as_ref(), width, height)
        };
        if let Some(pixbuf) = pixbuf {
            clear_remote_binding(key);
            apply_image_pixbuf(image, &pixbuf);
            stop_and_hide_spinner(&spinner);
            return true;
        }
        let _ = fs::remove_file(&target);
    }

    let (job_id, overflow) = PENDING_REMOTE_FETCHES.with(|fetches| {
        let mut fetches = fetches.borrow_mut();
        if let Some(pending) = fetches.get_mut(&target) {
            let waiter = (key, token);
            if !pending.waiters.contains(&waiter) {
                pending.waiters.push(waiter);
            }
            (Some(pending.id), false)
        } else {
            let id = NEXT_REMOTE_FETCH_ID.fetch_add(1, Ordering::Relaxed);
            let job = RemoteFetchJob {
                id,
                source: source.to_string(),
                target: target.clone(),
                kind,
            };
            let pool = remote_fetch_pool();
            let mut pending = pool
                .jobs
                .pending
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            if pending.len() >= FETCH_QUEUE_CAPACITY {
                (None, true)
            } else {
                pending.push_back(job);
                drop(pending);
                pool.jobs.ready.notify_one();
                fetches.insert(
                    target.clone(),
                    PendingRemoteFetch {
                        id,
                        waiters: vec![(key, token)],
                    },
                );
                (Some(id), false)
            }
        }
    });

    if overflow {
        // The bounded queue is full: fail this bind without blocking GTK and
        // leave no persistent failure entry, so a later bind retries.
        clear_remote_binding(key);
        stop_and_hide_spinner(&spinner);
        return false;
    }

    REMOTE_IMAGE_BINDINGS.with(|bindings| {
        if let Some(binding) = bindings.borrow_mut().get_mut(&key) {
            binding.job_id = job_id;
        }
    });
    schedule_remote_poll();
    true
}

fn bind_remote_image(image: &gtk::Image, source: &str, size: i32) {
    let _ = bind_remote_image_impl(image, source, size, size, RemoteSourceKind::Icon, None);
}

fn process_remote_result(result: RemoteFetchResult) {
    process_lightbox_fetch_result(&result);
    let waiters = PENDING_REMOTE_FETCHES.with(|fetches| {
        let mut fetches = fetches.borrow_mut();
        let expected_id = fetches.get(&result.target).map(|fetch| fetch.id);
        if expected_id == Some(result.id) {
            fetches
                .remove(&result.target)
                .map(|fetch| fetch.waiters)
                .unwrap_or_default()
        } else {
            Vec::new()
        }
    });

    for (key, token) in waiters {
        // Drop stale tokens and stale widget refs before touching GTK state.
        let binding = REMOTE_IMAGE_BINDINGS.with(|bindings| {
            let mut bindings = bindings.borrow_mut();
            let current = bindings.get(&key).is_some_and(|binding| {
                binding.source == result.source
                    && binding.token == token
                    && binding.job_id == Some(result.id)
            });
            if current {
                bindings.remove(&key)
            } else {
                None
            }
        });
        let Some(binding) = binding else {
            continue;
        };

        if binding.kind == RemoteSourceKind::Screenshot {
            // Never decode a freshly downloaded screenshot on the GTK thread;
            // hand it to the decode pool and keep the spinner until it lands.
            if !result.success {
                stop_and_hide_spinner(&binding.spinner);
                continue;
            }
            let Some(image) = binding.image.upgrade() else {
                stop_and_hide_spinner(&binding.spinner);
                continue;
            };
            let Some(frame_key) = screenshot_frame_key_for_image(&image) else {
                stop_and_hide_spinner(&binding.spinner);
                continue;
            };
            let token = SCREENSHOT_SLIDES.with(|slides| {
                slides.borrow().get(&frame_key).and_then(|slide| {
                    if slide.requested_url == result.source {
                        Some(slide.decode_token)
                    } else {
                        None
                    }
                })
            });
            let Some(token) = token else {
                stop_and_hide_spinner(&binding.spinner);
                continue;
            };
            enqueue_screenshot_decode(
                frame_key,
                token,
                binding.target.clone(),
                binding.width,
                binding.height,
            );
            continue;
        }

        stop_and_hide_spinner(&binding.spinner);
        if !result.success {
            continue;
        }
        let Some(image) = binding.image.upgrade() else {
            continue;
        };
        let target_path = binding.target.to_string_lossy();
        if let Some(pixbuf) = load_scaled(target_path.as_ref(), binding.width, binding.height) {
            apply_image_pixbuf(&image, &pixbuf);
        }
    }
}

fn poll_remote_images() -> bool {
    let results = remote_fetch_pool()
        .results
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    loop {
        match results.try_recv() {
            Ok(result) => process_remote_result(result),
            Err(mpsc::TryRecvError::Empty) | Err(mpsc::TryRecvError::Disconnected) => break,
        }
    }
    REMOTE_IMAGE_BINDINGS.with(|bindings| !bindings.borrow().is_empty())
        || LIGHTBOX_PENDING.with(|pending| !pending.borrow().is_empty())
}

fn schedule_remote_poll() {
    if REMOTE_POLL_SCHEDULED.swap(true, Ordering::AcqRel) {
        return;
    }
    glib::timeout_add_local(Duration::from_millis(REMOTE_POLL_INTERVAL_MS), || {
        if poll_remote_images() {
            glib::ControlFlow::Continue
        } else {
            REMOTE_POLL_SCHEDULED.store(false, Ordering::Release);
            glib::ControlFlow::Break
        }
    });
}

thread_local! {
    static SYMBOLIC_ICON_CACHE: RefCell<HashMap<String, String>> = RefCell::new(HashMap::new());
}

/// Prefer the XSI (xapp-symbolic-icons) equivalent of a `*-symbolic` icon name,
/// falling back to the original name when XSI is not installed. Non-symbolic
/// names are returned unchanged. Mirrors `p3/app/gtk_common.resolve_symbolic_icon`.
fn resolve_symbolic_icon(name: &str) -> String {
    if !name.ends_with("-symbolic") {
        return name.to_string();
    }
    if let Some(cached) = SYMBOLIC_ICON_CACHE.with(|cache| cache.borrow().get(name).cloned()) {
        return cached;
    }
    let base = &name[..name.len() - "-symbolic".len()];
    let mapped = match base {
        "application-x-addon" => "addon",
        "system-reboot" => "reboot",
        "system-search" => "search",
        "emblem-web" => "insert-link",
        other => other,
    };
    let xsi = format!("xsi-{mapped}-symbolic");
    let resolved = if gtk::IconTheme::default().is_some_and(|theme| theme.has_icon(&xsi)) {
        xsi
    } else {
        name.to_string()
    };
    SYMBOLIC_ICON_CACHE.with(|cache| {
        let mut cache = cache.borrow_mut();
        if cache.len() >= 512 {
            cache.clear();
        }
        cache.insert(name.to_string(), resolved.clone());
    });
    resolved
}

fn set_image_source(image: &gtk::Image, icon_path: &str, icon_name: &str, size: i32) {
    clear_remote_binding(widget_key(image));

    if !icon_path.is_empty() {
        if let Some(pixbuf) = load_scaled(icon_path, size, size) {
            apply_image_pixbuf(image, &pixbuf);
            return;
        }
    }

    if is_remote_image(icon_name) {
        image.set_from_icon_name(Some("application-x-executable"), gtk::IconSize::Dialog);
        image.set_pixel_size(size);
        bind_remote_image(image, icon_name, size);
        return;
    }

    let name = if icon_name.is_empty() {
        "application-x-executable".to_string()
    } else {
        resolve_symbolic_icon(icon_name)
    };
    image.set_from_icon_name(Some(&name), gtk::IconSize::Dialog);
    image.set_pixel_size(size);
}

fn set_remote_icon_async(image: &gtk::Image, source: &str, size: i32) {
    clear_remote_binding(widget_key(image));
    let target = remote_icon_path(source);
    if target.is_file() {
        let target_path = target.to_string_lossy();
        if let Some(pixbuf) = cached_scaled(target_path.as_ref(), size, size) {
            apply_image_pixbuf(image, &pixbuf);
            return;
        }
        image.set_from_icon_name(Some("application-x-executable"), gtk::IconSize::Dialog);
        image.set_pixel_size(size);
        let key = widget_key(image);
        let token = NEXT_ICON_DECODE_TOKEN.fetch_add(1, Ordering::AcqRel);
        ICON_DECODE_STATES.with(|states| {
            states.borrow_mut().insert(
                key,
                IconDecodeState {
                    token,
                    image: image.downgrade(),
                    width: size,
                    height: size,
                },
            );
        });
        enqueue_decode(
            DecodeTarget::Icon {
                image_key: key,
                token,
            },
            target,
            size,
            size,
        );
        return;
    }
    image.set_from_icon_name(Some("application-x-executable"), gtk::IconSize::Dialog);
    image.set_pixel_size(size);
    bind_remote_image(image, source, size);
}

/// App-page header variant: remote icons that are already cached are decoded
/// off the GTK thread so opening the page does not stall on icon decoding.
fn set_image_source_async(image: &gtk::Image, icon_path: &str, icon_name: &str, size: i32) {
    if icon_path.is_empty() && is_remote_image(icon_name) {
        set_remote_icon_async(image, icon_name, size.max(1));
    } else {
        set_image_source(image, icon_path, icon_name, size);
    }
}

fn image(icon_path: &str, icon_name: &str, size: i32) -> gtk::Image {
    let img = gtk::Image::new();
    set_image_source(&img, icon_path, icon_name, size);
    img
}

#[derive(Clone)]
struct CategoryWatermarkState {
    drawing: gtk::DrawingArea,
    pixbuf: Option<Pixbuf>,
    icon_path: String,
    pending_width: i32,
    pending_height: i32,
    rendered_width: i32,
    rendered_height: i32,
    render_scheduled: bool,
}

thread_local! {
    static CATEGORY_WATERMARKS: RefCell<HashMap<usize, CategoryWatermarkState>> =
        RefCell::new(HashMap::new());
}

fn widget_key<W: IsA<gtk::Widget>>(widget: &W) -> usize {
    let ptr: *mut gtk::ffi::GtkWidget = widget.as_ref().to_glib_none().0;
    ptr as usize
}

fn corner_coverage(x: usize, y: usize, width: usize, height: usize, radius: f64) -> f64 {
    if radius <= 0.0 {
        return 1.0;
    }
    let px = x as f64 + 0.5;
    let py = y as f64 + 0.5;
    let right = width as f64 - px;
    let bottom = height as f64 - py;
    let dx = if px < radius {
        radius - px
    } else if right < radius {
        radius - right
    } else {
        0.0
    };
    let dy = if py < radius {
        radius - py
    } else if bottom < radius {
        radius - bottom
    } else {
        0.0
    };
    if dx == 0.0 || dy == 0.0 {
        return 1.0;
    }
    let distance = (dx * dx + dy * dy).sqrt();
    (radius + 0.5 - distance).clamp(0.0, 1.0)
}

fn category_watermark_pixbuf(path: &str, width: i32, height: i32) -> Option<Pixbuf> {
    if width <= 0 || height <= 0 || path.is_empty() {
        return None;
    }
    let cache_key = pixbuf_cache_key(path, width, height)?;
    if let Some(cached) = WATERMARK_CACHE.with(|cache| cache.borrow_mut().get(&cache_key)) {
        return Some(cached);
    }

    let supersample = 2usize;
    let icon_size = ((height as f64 * 1.70).round() as i32).max(1);
    let icon_size_ss = icon_size.saturating_mul(supersample as i32);
    let icon_x = (-height as f64 * 0.42).round() as isize;
    // Vertically center the oversized watermark, then nudge it 12px down:
    // the bleed crop otherwise hides the top edge of icons whose important
    // artwork concentrates there.
    let icon_y = ((height - icon_size) as f64 / 2.0).round() as isize + 10;
    let source = load_scaled(path, icon_size_ss, icon_size_ss)?;

    let sw = source.width().max(0) as usize;
    let sh = source.height().max(0) as usize;
    let stride = source.rowstride().max(0) as usize;
    let channels = source.n_channels().max(0) as usize;
    let has_alpha = source.has_alpha();
    if channels < 3 || stride < sw.saturating_mul(channels) {
        return None;
    }

    let bytes = source.read_pixel_bytes();
    let pixels = bytes.as_ref();
    if pixels.len() < stride.saturating_mul(sh) {
        return None;
    }

    let tw = width as usize;
    let th = height as usize;
    let mut output = vec![0u8; tw.saturating_mul(th).saturating_mul(4)];
    let use_alpha = has_alpha && channels >= 4;
    let ss = supersample as isize;
    let icon_x_ss = icon_x.saturating_mul(ss);
    let icon_y_ss = icon_y.saturating_mul(ss);

    // Integer supersample offsets are always (2*x - icon, 2*y - icon).
    let tw_i = tw as isize;
    let th_i = th as isize;
    let sw_i = sw as isize;
    let sh_i = sh as isize;
    let start_x = icon_x.clamp(0, tw_i) as usize;
    let end_x = {
        let raw = sw_i.saturating_add(icon_x_ss);
        if raw <= 0 {
            0
        } else {
            (raw / 2).min(tw_i) as usize
        }
    };
    let start_y = icon_y.clamp(0, th_i) as usize;
    let end_y = {
        let raw = sh_i.saturating_add(icon_y_ss);
        if raw <= 0 {
            0
        } else {
            (raw / 2).min(th_i) as usize
        }
    };
    for y in start_y..end_y {
        let source_y0 = (y as isize * ss - icon_y_ss) as usize;
        let near_y = y < 10 || y.saturating_add(10) >= th;
        for x in start_x..end_x {
            let source_x0 = (x as isize * ss - icon_x_ss) as usize;
            let out = (y * tw + x) * 4;
            let near_corner = near_y && (x < 10 || x.saturating_add(10) >= tw);

            // The icon ends at fractional source coverage near its right/bottom
            // edge: there only one of the four supersamples may be valid.
            if source_x0 + 1 >= sw || source_y0 + 1 >= sh {
                let mut alpha_sum = 0.0f64;
                let mut red_premul = 0.0f64;
                let mut green_premul = 0.0f64;
                let mut blue_premul = 0.0f64;
                for sy in 0..supersample {
                    let source_y = source_y0 + sy;
                    if source_y >= sh {
                        continue;
                    }
                    for sx in 0..supersample {
                        let source_x = source_x0 + sx;
                        if source_x >= sw {
                            continue;
                        }
                        let offset = source_y * stride + source_x * channels;
                        if offset + 2 >= pixels.len() {
                            continue;
                        }
                        let alpha = if use_alpha && offset + 3 < pixels.len() {
                            pixels[offset + 3] as f64 / 255.0
                        } else {
                            1.0
                        };
                        alpha_sum += alpha;
                        red_premul += pixels[offset] as f64 * alpha;
                        green_premul += pixels[offset + 1] as f64 * alpha;
                        blue_premul += pixels[offset + 2] as f64 * alpha;
                    }
                }
                let coverage = if near_corner {
                    corner_coverage(x, y, tw, th, 10.0)
                } else {
                    1.0
                };
                let alpha = (alpha_sum / 4.0) * coverage;
                if alpha_sum > 0.0 {
                    output[out] = (red_premul / alpha_sum).round().clamp(0.0, 255.0) as u8;
                    output[out + 1] = (green_premul / alpha_sum).round().clamp(0.0, 255.0) as u8;
                    output[out + 2] = (blue_premul / alpha_sum).round().clamp(0.0, 255.0) as u8;
                }
                output[out + 3] = (alpha * 255.0).round().clamp(0.0, 255.0) as u8;
                continue;
            }

            let offset = source_y0 * stride + source_x0 * channels;
            let offset_right = offset + channels;
            let offset_bottom = offset + stride;
            let offset_bottom_right = offset_bottom + channels;

            if use_alpha {
                let a0 = pixels[offset + 3] as u32;
                let a1 = pixels[offset_right + 3] as u32;
                let a2 = pixels[offset_bottom + 3] as u32;
                let a3 = pixels[offset_bottom_right + 3] as u32;
                let sum_a = a0 + a1 + a2 + a3;
                if sum_a == 0 {
                    continue;
                }
                let sum_r = pixels[offset] as u32 * a0
                    + pixels[offset_right] as u32 * a1
                    + pixels[offset_bottom] as u32 * a2
                    + pixels[offset_bottom_right] as u32 * a3;
                let sum_g = pixels[offset + 1] as u32 * a0
                    + pixels[offset_right + 1] as u32 * a1
                    + pixels[offset_bottom + 1] as u32 * a2
                    + pixels[offset_bottom_right + 1] as u32 * a3;
                let sum_b = pixels[offset + 2] as u32 * a0
                    + pixels[offset_right + 2] as u32 * a1
                    + pixels[offset_bottom + 2] as u32 * a2
                    + pixels[offset_bottom_right + 2] as u32 * a3;
                let half = sum_a / 2;
                output[out] = ((sum_r + half) / sum_a) as u8;
                output[out + 1] = ((sum_g + half) / sum_a) as u8;
                output[out + 2] = ((sum_b + half) / sum_a) as u8;
                output[out + 3] = if near_corner {
                    let coverage = corner_coverage(x, y, tw, th, 10.0);
                    ((sum_a as f64 / 4.0 * coverage).round().clamp(0.0, 255.0)) as u8
                } else {
                    ((sum_a + 2) / 4).min(255) as u8
                };
            } else {
                let sum_r = pixels[offset] as u32
                    + pixels[offset_right] as u32
                    + pixels[offset_bottom] as u32
                    + pixels[offset_bottom_right] as u32;
                let sum_g = pixels[offset + 1] as u32
                    + pixels[offset_right + 1] as u32
                    + pixels[offset_bottom + 1] as u32
                    + pixels[offset_bottom_right + 1] as u32;
                let sum_b = pixels[offset + 2] as u32
                    + pixels[offset_right + 2] as u32
                    + pixels[offset_bottom + 2] as u32
                    + pixels[offset_bottom_right + 2] as u32;
                output[out] = ((sum_r + 2) / 4) as u8;
                output[out + 1] = ((sum_g + 2) / 4) as u8;
                output[out + 2] = ((sum_b + 2) / 4) as u8;
                output[out + 3] = if near_corner {
                    let coverage = corner_coverage(x, y, tw, th, 10.0);
                    (255.0 * coverage).round().clamp(0.0, 255.0) as u8
                } else {
                    255
                };
            }
        }
    }

    let bytes = glib::Bytes::from_owned(output);
    let pixbuf = Pixbuf::from_bytes(
        &bytes,
        gdk_pixbuf::Colorspace::Rgb,
        true,
        8,
        width,
        height,
        width.saturating_mul(4),
    );
    WATERMARK_CACHE.with(|cache| {
        cache.borrow_mut().insert(cache_key, pixbuf.clone());
    });
    Some(pixbuf)
}

fn register_category_watermark(
    surface: &gtk::Widget,
    drawing: &gtk::DrawingArea,
    icon_path: String,
) {
    let key = widget_key(surface);
    CATEGORY_WATERMARKS.with(|states| {
        states.borrow_mut().insert(
            key,
            CategoryWatermarkState {
                drawing: drawing.clone(),
                pixbuf: None,
                icon_path,
                pending_width: 0,
                pending_height: 0,
                rendered_width: 0,
                rendered_height: 0,
                render_scheduled: false,
            },
        );
    });

    surface.connect_size_allocate(move |widget, allocation| {
        let should_schedule = CATEGORY_WATERMARKS.with(|states| {
            let mut states = states.borrow_mut();
            let Some(state) = states.get_mut(&key) else {
                return false;
            };
            let width = allocation.width();
            let height = allocation.height();
            let changed = state.pending_width != width || state.pending_height != height;
            state.pending_width = width;
            state.pending_height = height;

            if changed && !state.render_scheduled {
                state.render_scheduled = true;
                true
            } else {
                false
            }
        });

        if should_schedule {
            // Startup/language transitions still use their explicit cooperative
            // barriers. For ordinary post-startup reallocations, coalesce repeated
            // size-allocate signals into one idle render so window resizing and
            // AppStream/Featured layout churn cannot leave a stale watermark or
            // synchronously rasterize every intermediate size.
            let widget = widget.clone();
            glib::idle_add_local_once(move || {
                CATEGORY_WATERMARKS.with(|states| {
                    if let Some(state) = states.borrow_mut().get_mut(&key) {
                        state.render_scheduled = false;
                    }
                });
                let _ = flush_category_surface(&widget);
            });
        }
    });

    surface.connect_destroy(move |_| {
        CATEGORY_WATERMARKS.with(|states| {
            states.borrow_mut().remove(&key);
        });
    });

    drawing.connect_draw(move |_drawing, cr| {
        let pixbuf = CATEGORY_WATERMARKS.with(|states| {
            states
                .borrow()
                .get(&key)
                .and_then(|state| state.pixbuf.clone())
        });
        if let Some(pixbuf) = pixbuf {
            cr.set_source_pixbuf(&pixbuf, 0.0, 0.0);
            let _ = cr.paint();
        }
        glib::Propagation::Proceed
    });
}

fn flush_category_surface(widget: &gtk::Widget) -> bool {
    let key = widget_key(widget);
    let request = CATEGORY_WATERMARKS.with(|states| {
        let states = states.borrow();
        let state = states.get(&key)?;
        if state.pending_width <= 0
            || state.pending_height <= 0
            || (state.pixbuf.is_some()
                && state.pending_width == state.rendered_width
                && state.pending_height == state.rendered_height)
        {
            return None;
        }
        Some((
            state.icon_path.clone(),
            state.pending_width,
            state.pending_height,
        ))
    });

    let Some((path, width, height)) = request else {
        return false;
    };
    let Some(pixbuf) = category_watermark_pixbuf(&path, width, height) else {
        return false;
    };

    CATEGORY_WATERMARKS.with(|states| {
        if let Some(state) = states.borrow_mut().get_mut(&key) {
            state.pixbuf = Some(pixbuf);
            state.rendered_width = width;
            state.rendered_height = height;
            state.drawing.queue_draw();
        }
    });
    true
}

fn category_surface_has_pending_render(widget: &gtk::Widget) -> bool {
    let key = widget_key(widget);
    CATEGORY_WATERMARKS.with(|states| {
        let states = states.borrow();
        let Some(state) = states.get(&key) else {
            return false;
        };

        // A registered category surface is not ready until GTK has allocated it
        // and the allocation-sized watermark for that exact size exists.
        state.pending_width <= 0
            || state.pending_height <= 0
            || state.pixbuf.is_none()
            || state.pending_width != state.rendered_width
            || state.pending_height != state.rendered_height
    })
}

fn category_tree_has_pending_render(widget: &gtk::Widget) -> bool {
    if category_surface_has_pending_render(widget) {
        return true;
    }

    if let Ok(container) = widget.clone().downcast::<gtk::Container>() {
        for child in container.children() {
            if category_tree_has_pending_render(&child) {
                return true;
            }
        }
    }
    false
}

fn flush_category_tree(widget: &gtk::Widget, remaining: &mut usize, unlimited: bool) -> usize {
    let mut rendered = 0usize;
    if (unlimited || *remaining > 0) && flush_category_surface(widget) {
        rendered += 1;
        if !unlimited {
            *remaining = remaining.saturating_sub(1);
        }
    }
    if !unlimited && *remaining == 0 {
        return rendered;
    }

    if let Ok(container) = widget.clone().downcast::<gtk::Container>() {
        for child in container.children() {
            rendered += flush_category_tree(&child, remaining, unlimited);
            if !unlimited && *remaining == 0 {
                break;
            }
        }
    }
    rendered
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_has_pending_render_work(root: *mut gtk::ffi::GtkWidget) -> bool {
    if root.is_null() {
        return false;
    }
    ensure_gtk_initialized();
    let root: gtk::Widget = from_glib_none(root);
    category_tree_has_pending_render(&root)
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_flush_category_watermarks(
    root: *mut gtk::ffi::GtkWidget,
    max_count: usize,
) -> usize {
    if root.is_null() {
        return 0;
    }
    ensure_gtk_initialized();
    let root: gtk::Widget = from_glib_none(root);
    let unlimited = max_count == 0;
    let mut remaining = max_count;
    flush_category_tree(&root, &mut remaining, unlimited)
}

fn ensure_gtk_initialized() {
    if !gtk::is_initialized() {
        unsafe {
            gtk::set_initialized();
        }
    }
}

fn stack_remove_child(stack: &gtk::Stack, child: &gtk::Widget, destroy: bool) -> bool {
    if child.parent().as_ref() != Some(stack.upcast_ref::<gtk::Widget>()) {
        return false;
    }
    stack.remove(child);
    if destroy {
        unsafe {
            child.destroy();
        }
    }
    true
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_stack_add_scrolled_flowbox(
    stack: *mut gtk::ffi::GtkWidget,
    flowbox: *mut gtk::ffi::GtkWidget,
    name: *const c_char,
) -> bool {
    ensure_gtk_initialized();
    if stack.is_null() || flowbox.is_null() || name.is_null() {
        return false;
    }

    let stack: gtk::Stack = from_glib_none(stack as *mut gtk::ffi::GtkStack);
    let flowbox: gtk::FlowBox = from_glib_none(flowbox as *mut gtk::ffi::GtkFlowBox);
    let name = cstr(name);
    if name.is_empty() || stack.child_by_name(&name).is_some() {
        return false;
    }

    let scrolled = gtk::ScrolledWindow::new(None::<&gtk::Adjustment>, None::<&gtk::Adjustment>);
    scrolled.add(&flowbox);
    stack.add_named(&scrolled, &name);
    scrolled.show_all();
    true
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_stack_add_category_browser(
    stack: *mut gtk::ffi::GtkWidget,
    available_flowbox: *mut gtk::ffi::GtkWidget,
    installed_flowbox: *mut gtk::ffi::GtkWidget,
    name: *const c_char,
    available_label: *const c_char,
    installed_label: *const c_char,
) -> bool {
    ensure_gtk_initialized();
    if stack.is_null()
        || available_flowbox.is_null()
        || installed_flowbox.is_null()
        || name.is_null()
        || available_label.is_null()
        || installed_label.is_null()
    {
        return false;
    }

    let stack: gtk::Stack = from_glib_none(stack as *mut gtk::ffi::GtkStack);
    let available_flowbox: gtk::FlowBox =
        from_glib_none(available_flowbox as *mut gtk::ffi::GtkFlowBox);
    let installed_flowbox: gtk::FlowBox =
        from_glib_none(installed_flowbox as *mut gtk::ffi::GtkFlowBox);
    let name = cstr(name);
    if name.is_empty() || stack.child_by_name(&name).is_some() {
        return false;
    }

    available_flowbox.set_widget_name("linuxtoys-category-available-flowbox");
    installed_flowbox.set_widget_name("linuxtoys-category-installed-flowbox");

    let available_scroller =
        gtk::ScrolledWindow::new(None::<&gtk::Adjustment>, None::<&gtk::Adjustment>);
    available_scroller.set_policy(gtk::PolicyType::Never, gtk::PolicyType::Automatic);
    available_scroller.add(&available_flowbox);

    let installed_scroller =
        gtk::ScrolledWindow::new(None::<&gtk::Adjustment>, None::<&gtk::Adjustment>);
    installed_scroller.set_policy(gtk::PolicyType::Never, gtk::PolicyType::Automatic);
    installed_scroller.add(&installed_flowbox);

    let tabs = gtk::Stack::new();
    tabs.set_widget_name("linuxtoys-category-tabs");
    tabs.set_transition_type(gtk::StackTransitionType::None);
    tabs.set_transition_duration(140);
    tabs.add_titled(&available_scroller, "available", &cstr(available_label));
    tabs.add_titled(&installed_scroller, "installed", &cstr(installed_label));

    let switcher = gtk::StackSwitcher::new();
    switcher.set_widget_name("linuxtoys-category-switcher");
    switcher.style_context().add_class("category-footer-tabs");
    switcher.set_stack(Some(&tabs));
    switcher.set_halign(gtk::Align::Fill);
    switcher.set_hexpand(true);
    // Footer tabs are deliberately flush with the category view edges.
    switcher.set_margin_start(0);
    switcher.set_margin_end(0);
    switcher.set_margin_top(0);
    switcher.set_margin_bottom(0);
    for child in switcher.children() {
        child.set_hexpand(true);
        child.set_halign(gtk::Align::Fill);
    }

    let view = gtk::Box::new(gtk::Orientation::Vertical, 0);
    view.set_widget_name("linuxtoys-category-browser");
    // The selected category contents own the expanding body. Keep the switcher
    // outside either ScrolledWindow and pinned to the bottom as a fixed footer.
    view.pack_start(&tabs, true, true, 0);
    view.pack_end(&switcher, false, false, 0);
    stack.add_named(&view, &name);
    view.show_all();
    tabs.set_visible_child(&available_scroller);
    tabs.set_transition_type(gtk::StackTransitionType::Crossfade);
    true
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_stack_attach_child(
    stack: *mut gtk::ffi::GtkWidget,
    child: *mut gtk::ffi::GtkWidget,
    name: *const c_char,
    make_visible: u8,
) -> bool {
    ensure_gtk_initialized();
    if stack.is_null() || child.is_null() || name.is_null() {
        return false;
    }

    let stack: gtk::Stack = from_glib_none(stack as *mut gtk::ffi::GtkStack);
    let child: gtk::Widget = from_glib_none(child);
    let name = cstr(name);
    if name.is_empty() || stack.child_by_name(&name).is_some() {
        return false;
    }

    stack.add_named(&child, &name);
    child.show_all();
    if make_visible != 0 {
        stack.set_visible_child(&child);
    }
    true
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_stack_remove_child(
    stack: *mut gtk::ffi::GtkWidget,
    child: *mut gtk::ffi::GtkWidget,
    destroy: u8,
) -> bool {
    ensure_gtk_initialized();
    if stack.is_null() || child.is_null() {
        return false;
    }
    let stack: gtk::Stack = from_glib_none(stack as *mut gtk::ffi::GtkStack);
    let child: gtk::Widget = from_glib_none(child);
    stack_remove_child(&stack, &child, destroy != 0)
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_stack_remove_child_after_transition(
    stack: *mut gtk::ffi::GtkWidget,
    child: *mut gtk::ffi::GtkWidget,
    destroy: u8,
    extra_delay_ms: u32,
) -> bool {
    ensure_gtk_initialized();
    if stack.is_null() || child.is_null() {
        return false;
    }

    let stack: gtk::Stack = from_glib_none(stack as *mut gtk::ffi::GtkStack);
    let child: gtk::Widget = from_glib_none(child);
    if child.parent().as_ref() != Some(stack.upcast_ref::<gtk::Widget>()) {
        return false;
    }

    let delay_ms = stack
        .transition_duration()
        .max(1)
        .saturating_add(extra_delay_ms);

    glib::timeout_add_local_once(
        std::time::Duration::from_millis(delay_ms as u64),
        move || {
            let _ = stack_remove_child(&stack, &child, destroy != 0);
        },
    );
    true
}

#[no_mangle]
pub extern "C" fn lt_gui_abi_version() -> u32 {
    26
}

fn command_stdout(program: &str, args: &[&str]) -> Option<String> {
    let output = Command::new(program).args(args).output().ok()?;
    if !output.status.success() {
        return None;
    }
    Some(String::from_utf8_lossy(&output.stdout).trim().to_string())
}

fn package_icon_cache_dir() -> PathBuf {
    if let Some(cache) = std::env::var_os("XDG_CACHE_HOME").filter(|v| !v.is_empty()) {
        return PathBuf::from(cache).join("linuxtoys/package-icons");
    }
    if let Some(home) = std::env::var_os("HOME").filter(|v| !v.is_empty()) {
        return PathBuf::from(home).join(".cache/linuxtoys/package-icons");
    }
    std::env::temp_dir().join("linuxtoys/package-icons")
}

fn command_output_bytes(program: &str, args: &[&str]) -> Option<Vec<u8>> {
    let output = Command::new(program).args(args).output().ok()?;
    output.status.success().then_some(output.stdout)
}

fn piped_output_bytes(
    first_program: &str,
    first_args: &[&str],
    second_program: &str,
    second_args: &[&str],
) -> Option<Vec<u8>> {
    let mut first = Command::new(first_program)
        .args(first_args)
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let stdout = first.stdout.take()?;
    let second = Command::new(second_program)
        .args(second_args)
        .stdin(Stdio::from(stdout))
        .stderr(Stdio::null())
        .output()
        .ok()?;
    let first_status = first.wait().ok()?;
    (first_status.success() && second.status.success()).then_some(second.stdout)
}

fn normalize_archive_member(value: &str) -> String {
    value
        .trim()
        .trim_start_matches("./")
        .trim_start_matches('/')
        .to_string()
}

fn tar_stream_members(program: &str, args: &[&str]) -> Option<Vec<String>> {
    let bytes = piped_output_bytes(program, args, "tar", &["-tf", "-"])?;
    Some(
        String::from_utf8_lossy(&bytes)
            .lines()
            .map(normalize_archive_member)
            .filter(|v| !v.is_empty())
            .collect(),
    )
}

fn tar_stream_member(program: &str, args: &[&str], member: &str) -> Option<Vec<u8>> {
    // GNU tar normally preserves the spelling returned by -tf. Debian payloads
    // commonly use ./usr/..., so try both canonical spellings without extracting.
    for candidate in [member.to_string(), format!("./{member}")] {
        if let Some(bytes) = piped_output_bytes(program, args, "tar", &["-xOf", "-", &candidate]) {
            return Some(bytes);
        }
    }
    None
}

fn bsdtar_members(path: &str) -> Option<Vec<String>> {
    let bytes = command_output_bytes("bsdtar", &["-tf", path])?;
    Some(
        String::from_utf8_lossy(&bytes)
            .lines()
            .map(normalize_archive_member)
            .filter(|v| !v.is_empty())
            .collect(),
    )
}

fn bsdtar_member(path: &str, member: &str) -> Option<Vec<u8>> {
    for candidate in [member.to_string(), format!("./{member}")] {
        if let Some(bytes) = command_output_bytes("bsdtar", &["-xOf", path, &candidate]) {
            return Some(bytes);
        }
    }
    None
}

fn rpm_members(path: &str) -> Option<Vec<String>> {
    let bytes = piped_output_bytes("rpm2cpio", &[path], "cpio", &["-t", "--quiet"])?;
    Some(
        String::from_utf8_lossy(&bytes)
            .lines()
            .map(normalize_archive_member)
            .filter(|v| !v.is_empty())
            .collect(),
    )
}

fn rpm_member(path: &str, member: &str) -> Option<Vec<u8>> {
    for candidate in [format!("./{member}"), member.to_string()] {
        if let Some(bytes) = piped_output_bytes(
            "rpm2cpio",
            &[path],
            "cpio",
            &["-i", "--quiet", "--to-stdout", &candidate],
        ) {
            if !bytes.is_empty() {
                return Some(bytes);
            }
        }
    }
    None
}

fn appimage_squashfs_offset(path: &str) -> Option<u64> {
    // Type-2 AppImages append a SquashFS filesystem to the ELF launcher. Locate
    // the SquashFS magic without executing the untrusted AppImage.
    let mut file = fs::File::open(path).ok()?;
    let mut buffer = [0u8; 1024 * 1024];
    let mut absolute = 0u64;
    let mut overlap = Vec::<u8>::new();
    loop {
        let count = file.read(&mut buffer).ok()?;
        if count == 0 {
            break;
        }
        let mut data = overlap.clone();
        data.extend_from_slice(&buffer[..count]);
        if let Some(pos) = data.windows(4).position(|w| w == b"hsqs") {
            return Some(absolute.saturating_sub(overlap.len() as u64) + pos as u64);
        }
        overlap.clear();
        let keep = count.min(3);
        overlap.extend_from_slice(&buffer[count - keep..count]);
        absolute += count as u64;
    }
    None
}

fn squashfs_members(path: &str, offset: Option<u64>) -> Option<Vec<String>> {
    let mut command = Command::new("unsquashfs");
    command.arg("-ll");
    if let Some(offset) = offset {
        command.arg("-o").arg(offset.to_string());
    }
    command.arg(path);
    let output = command.output().ok()?;
    if !output.status.success() {
        return None;
    }
    let mut members = Vec::new();
    for line in String::from_utf8_lossy(&output.stdout).lines() {
        // unsquashfs -ll prefixes metadata, then squashfs-root/<member>.
        let Some(pos) = line.find("squashfs-root/") else {
            continue;
        };
        let member = normalize_archive_member(&line[pos + "squashfs-root/".len()..]);
        if !member.is_empty() {
            members.push(member);
        }
    }
    Some(members)
}

fn squashfs_member(path: &str, offset: Option<u64>, member: &str) -> Option<Vec<u8>> {
    let mut command = Command::new("unsquashfs");
    command.arg("-cat");
    if let Some(offset) = offset {
        command.arg("-o").arg(offset.to_string());
    }
    command.arg(path).arg(member);
    let output = command.output().ok()?;
    output.status.success().then_some(output.stdout)
}

fn package_members(path: &str, kind: &str) -> Option<Vec<String>> {
    match kind {
        // dpkg-deb supplies the tar payload; GNU tar only lists it. No payload
        // file is materialized here.
        "deb" => tar_stream_members("dpkg-deb", &["--fsys-tarfile", path]),
        "arch" => bsdtar_members(path),
        "rpm" => rpm_members(path),
        "snap" => squashfs_members(path, None),
        "appimage" => squashfs_members(path, appimage_squashfs_offset(path)),
        _ => None,
    }
}

fn package_member(path: &str, kind: &str, member: &str) -> Option<Vec<u8>> {
    match kind {
        "deb" => tar_stream_member("dpkg-deb", &["--fsys-tarfile", path], member),
        "arch" => bsdtar_member(path, member),
        "rpm" => rpm_member(path, member),
        "snap" => squashfs_member(path, None, member),
        "appimage" => squashfs_member(path, appimage_squashfs_offset(path), member),
        _ => None,
    }
}

fn desktop_icon_value(text: &str) -> Option<String> {
    let mut in_desktop_entry = false;
    for raw in text.lines() {
        let line = raw.trim();
        if line.starts_with('[') && line.ends_with(']') {
            in_desktop_entry = line == "[Desktop Entry]";
            continue;
        }
        if !in_desktop_entry || line.starts_with('#') {
            continue;
        }
        if let Some(value) = line.strip_prefix("Icon=") {
            let value = value.trim();
            if !value.is_empty() {
                return Some(value.to_string());
            }
        }
    }
    None
}

fn desktop_member_score(member: &str, package_name: &str, kind: &str) -> i32 {
    let normalized = normalize_archive_member(member);
    let lower = normalized.to_ascii_lowercase();
    if !lower.ends_with(".desktop") {
        return -1;
    }
    let canonical = lower.contains("usr/share/applications/")
        || lower.contains("share/applications/")
        || (kind == "snap" && lower.starts_with("meta/gui/"))
        || (kind == "appimage" && !lower.contains('/'));
    if !canonical {
        return -1;
    }
    let base = Path::new(&normalized)
        .file_stem()
        .and_then(|v| v.to_str())
        .unwrap_or_default();
    let mut score = 10;
    if base.eq_ignore_ascii_case(package_name) {
        score += 100;
    }
    if base
        .to_ascii_lowercase()
        .contains(&package_name.to_ascii_lowercase())
    {
        score += 25;
    }
    if lower.contains("share/applications/") {
        score += 10;
    }
    score
}

fn icon_member_score(member: &str, icon_value: &str, kind: &str) -> i32 {
    let normalized = normalize_archive_member(member);
    let lower = normalized.to_ascii_lowercase();
    if lower.contains("/symbolic/") || lower.ends_with("-symbolic.svg") {
        return -1;
    }

    let mut requested = icon_value.trim().trim_start_matches('/').to_string();
    if kind == "snap" || kind == "appimage" {
        requested = requested
            .replace("${SNAP}/", "")
            .replace("$SNAP/", "")
            .replace("${APPDIR}/", "")
            .replace("$APPDIR/", "");
    }
    let requested_path = Path::new(&requested);
    if requested.contains('/') {
        if normalized != requested && !normalized.ends_with(&format!("/{requested}")) {
            return -1;
        }
        return match requested_path
            .extension()
            .and_then(|v| v.to_str())
            .unwrap_or("")
            .to_ascii_lowercase()
            .as_str()
        {
            "svg" => 1000,
            "png" => 980,
            "xpm" => 940,
            _ => -1,
        };
    }

    let canonical = lower.contains("share/icons/")
        || lower.contains("share/pixmaps/")
        || (kind == "snap" && lower.starts_with("meta/gui/"))
        || (kind == "appimage" && !lower.contains('/'));
    if !canonical {
        return -1;
    }
    let requested_name = requested_path
        .file_name()
        .and_then(|v| v.to_str())
        .unwrap_or(&requested);
    let requested_stem = Path::new(requested_name)
        .file_stem()
        .and_then(|v| v.to_str())
        .unwrap_or(requested_name);
    let member_name = Path::new(&normalized)
        .file_name()
        .and_then(|v| v.to_str())
        .unwrap_or_default();
    let member_stem = Path::new(member_name)
        .file_stem()
        .and_then(|v| v.to_str())
        .unwrap_or_default();
    if Path::new(requested_name).extension().is_some() {
        if !member_name.eq_ignore_ascii_case(requested_name) {
            return -1;
        }
    } else if !member_stem.eq_ignore_ascii_case(requested_stem) {
        return -1;
    }

    let mut score = 100;
    if member_name.eq_ignore_ascii_case(requested_name) {
        score += 100;
    }
    if lower.ends_with(".svg") {
        score += 80;
    } else if lower.ends_with(".png") {
        score += 60;
    } else if lower.ends_with(".xpm") {
        score += 20;
    } else {
        return -1;
    }
    for (needle, bonus) in [
        ("/512x512/", 55),
        ("/256x256/", 50),
        ("/128x128/", 45),
        ("/96x96/", 40),
        ("/64x64/", 35),
        ("/48x48/", 30),
        ("/scalable/", 70),
    ] {
        if lower.contains(needle) {
            score += bonus;
            break;
        }
    }
    score
}

fn packaged_desktop_icon(path: &str, kind: &str, package_name: &str) -> Option<String> {
    // Strict policy and selective I/O: list members, read only candidate desktop
    // files, then read only the chosen icon. Never unpack the package payload.
    let entries = package_members(path, kind)?;
    let mut desktops: Vec<(i32, &String)> = entries
        .iter()
        .filter_map(|member| {
            let score = desktop_member_score(member, package_name, kind);
            (score >= 0).then_some((score, member))
        })
        .collect();
    desktops.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| a.1.cmp(b.1)));

    for (_, desktop_member) in desktops {
        let Some(desktop_bytes) = package_member(path, kind, desktop_member) else {
            continue;
        };
        if desktop_bytes.len() as u64 > REMOTE_ICON_LIMIT {
            continue;
        }
        let desktop = String::from_utf8_lossy(&desktop_bytes);
        let Some(icon_value) = desktop_icon_value(&desktop) else {
            continue;
        };
        let Some((_, icon_member)) = entries
            .iter()
            .filter_map(|member| {
                let score = icon_member_score(member, &icon_value, kind);
                (score >= 0).then_some((score, member))
            })
            .max_by(|a, b| a.0.cmp(&b.0).then_with(|| b.1.cmp(a.1)))
        else {
            continue;
        };

        let Some(icon_bytes) = package_member(path, kind, icon_member) else {
            continue;
        };
        if icon_bytes.is_empty() || icon_bytes.len() as u64 > REMOTE_ICON_LIMIT {
            continue;
        }

        let package_meta = fs::metadata(path).ok()?;
        let mut hasher = DefaultHasher::new();
        path.hash(&mut hasher);
        package_meta.len().hash(&mut hasher);
        package_meta
            .modified()
            .ok()?
            .duration_since(std::time::UNIX_EPOCH)
            .ok()?
            .as_nanos()
            .hash(&mut hasher);
        desktop_member.hash(&mut hasher);
        icon_member.hash(&mut hasher);
        let extension = Path::new(icon_member)
            .extension()
            .and_then(|v| v.to_str())
            .unwrap_or("img");
        let target = package_icon_cache_dir().join(format!("{:016x}.{extension}", hasher.finish()));
        if !target.is_file() {
            fs::create_dir_all(target.parent()?).ok()?;
            atomic_write_file(&target, &icon_bytes, &format!("{extension}.tmp")).ok()?;
        }
        return Some(target.to_string_lossy().into_owned());
    }
    None
}

fn deb_control_value(control: &str, field: &str) -> String {
    let prefix = format!("{field}:");
    let mut value = String::new();
    let mut collecting = false;
    for line in control.lines() {
        if collecting {
            if line.starts_with(' ') || line.starts_with('\t') {
                let part = line.trim();
                if !part.is_empty() && part != "." {
                    if !value.is_empty() {
                        value.push(' ');
                    }
                    value.push_str(part);
                }
                continue;
            }
            break;
        }
        if let Some(rest) = line.strip_prefix(&prefix) {
            value = rest.trim().to_string();
            collecting = true;
        }
    }
    value
}

fn pkginfo_value(text: &str, key: &str) -> String {
    let prefix = format!("{key} = ");
    text.lines()
        .find_map(|line| line.strip_prefix(&prefix).map(str::trim))
        .unwrap_or_default()
        .to_string()
}

fn local_package_metadata(path: &str) -> serde_json::Value {
    let file = Path::new(path);
    let basename = file.file_name().and_then(|v| v.to_str()).unwrap_or(path);
    let lower = basename.to_ascii_lowercase();
    let mut kind = "unknown";
    let mut format_label = "Package".to_string();
    let mut name = file
        .file_stem()
        .and_then(|v| v.to_str())
        .unwrap_or(basename)
        .to_string();
    let mut version = String::new();
    let mut architecture = String::new();
    let mut maintainer = String::new();
    let mut description = String::new();

    if lower.ends_with(".deb") {
        kind = "deb";
        format_label = "Debian package".to_string();
        if let Some(control) = command_stdout("dpkg-deb", &["-f", path]) {
            let value = deb_control_value(&control, "Package");
            if !value.is_empty() {
                name = value;
            }
            version = deb_control_value(&control, "Version");
            architecture = deb_control_value(&control, "Architecture");
            maintainer = deb_control_value(&control, "Maintainer");
            description = deb_control_value(&control, "Description");
        }
    } else if lower.ends_with(".rpm") {
        kind = "rpm";
        format_label = "RPM package".to_string();
        if let Some(output) = command_stdout(
            "rpm",
            &[
                "-qp",
                "--qf",
                "%{NAME}\\x1f%{VERSION}-%{RELEASE}\\x1f%{ARCH}\\x1f%{PACKAGER}\\x1f%{SUMMARY}",
                path,
            ],
        ) {
            let fields: Vec<&str> = output.split('\u{1f}').collect();
            if let Some(value) = fields.get(0).filter(|v| !v.is_empty()) {
                name = (*value).to_string();
            }
            version = fields.get(1).unwrap_or(&"").to_string();
            architecture = fields.get(2).unwrap_or(&"").to_string();
            maintainer = fields.get(3).unwrap_or(&"").to_string();
            description = fields.get(4).unwrap_or(&"").to_string();
        }
    } else if lower.contains(".pkg.tar.") || lower.ends_with(".pacman") {
        kind = "arch";
        format_label = "Arch Linux package".to_string();
        if let Some(info) = command_stdout("bsdtar", &["-xOf", path, ".PKGINFO"]) {
            let value = pkginfo_value(&info, "pkgname");
            if !value.is_empty() {
                name = value;
            }
            version = pkginfo_value(&info, "pkgver");
            architecture = pkginfo_value(&info, "arch");
            maintainer = pkginfo_value(&info, "packager");
            description = pkginfo_value(&info, "pkgdesc");
        }
    } else if lower.ends_with(".eopkg") {
        kind = "eopkg";
        format_label = "Solus package".to_string();
    } else if lower.ends_with(".flatpakref") {
        kind = "flatpakref";
        format_label = "Flatpak reference".to_string();
        if let Ok(text) = fs::read_to_string(file) {
            for line in text.lines() {
                if let Some(v) = line.strip_prefix("Name=") {
                    name = v.trim().to_string();
                } else if let Some(v) = line.strip_prefix("Title=") {
                    if !v.trim().is_empty() {
                        name = v.trim().to_string();
                    }
                } else if let Some(v) = line.strip_prefix("Comment=") {
                    description = v.trim().to_string();
                }
            }
        }
    } else if lower.ends_with(".flatpak") {
        kind = "flatpak";
        format_label = "Flatpak bundle".to_string();
    } else if lower.ends_with(".snap") {
        kind = "snap";
        format_label = "Snap package".to_string();
    } else if lower.ends_with(".appimage") {
        kind = "appimage";
        format_label = "AppImage".to_string();
        name = basename[..basename.len().saturating_sub(9)]
            .trim_end_matches('.')
            .to_string();
    }

    let size = fs::metadata(file).map(|m| m.len()).unwrap_or(0);
    let icon_path = if matches!(kind, "deb" | "rpm" | "arch" | "snap" | "appimage") {
        packaged_desktop_icon(path, kind, &name).unwrap_or_default()
    } else {
        String::new()
    };
    serde_json::json!({
        "kind": kind,
        "format_label": format_label,
        "name": name,
        "version": version,
        "architecture": architecture,
        "maintainer": maintainer,
        "description": description,
        "size": size,
        "icon_path": icon_path,
        "icon_name": "package-x-generic"
    })
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_inspect_local_package(
    path: *const c_char,
    output: *mut c_char,
    output_len: usize,
) -> bool {
    ensure_gtk_initialized();
    if path.is_null() || output.is_null() || output_len < 2 {
        return false;
    }
    let path = cstr(path);
    if path.is_empty() || !Path::new(&path).is_file() {
        return false;
    }
    let encoded = match serde_json::to_vec(&local_package_metadata(&path)) {
        Ok(value) => value,
        Err(_) => return false,
    };
    if encoded.len() + 1 > output_len {
        return false;
    }
    std::ptr::copy_nonoverlapping(encoded.as_ptr(), output as *mut u8, encoded.len());
    *(output.add(encoded.len())) = 0;
    true
}

/// Stage *data* in a sibling ``*.tmp`` file and rename it over *target*, so
/// readers never observe a partial icon cache entry.
fn atomic_write_file(
    target: &std::path::Path,
    data: &[u8],
    tmp_extension: &str,
) -> Result<(), String> {
    let tmp = target.with_extension(tmp_extension);
    fs::write(&tmp, data).map_err(|error| error.to_string())?;
    fs::rename(&tmp, target).map_err(|error| error.to_string())
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_set_image_source(
    image: *mut gtk::ffi::GtkWidget,
    icon_path: *const c_char,
    icon_name: *const c_char,
    size: i32,
) -> bool {
    ensure_gtk_initialized();
    if image.is_null() {
        return false;
    }
    let widget: gtk::Widget = from_glib_none(image);
    let image = match widget.downcast::<gtk::Image>() {
        Ok(image) => image,
        Err(_) => return false,
    };
    set_image_source(&image, &cstr(icon_path), &cstr(icon_name), size.max(1));
    true
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_set_image_source_async(
    image: *mut gtk::ffi::GtkWidget,
    icon_path: *const c_char,
    icon_name: *const c_char,
    size: i32,
) -> bool {
    ensure_gtk_initialized();
    if image.is_null() {
        return false;
    }
    let widget: gtk::Widget = from_glib_none(image);
    let image = match widget.downcast::<gtk::Image>() {
        Ok(image) => image,
        Err(_) => return false,
    };
    set_image_source_async(&image, &cstr(icon_path), &cstr(icon_name), size.max(1));
    true
}

/// Bind a fixed-size app-page image without clearing its previous pixbuf while
/// a remote source is downloading.
#[no_mangle]
pub unsafe extern "C" fn lt_gui_set_scaled_image_source(
    image: *mut gtk::ffi::GtkWidget,
    source: *const c_char,
    width: i32,
    height: i32,
    spinner: *mut gtk::ffi::GtkWidget,
) -> bool {
    ensure_gtk_initialized();
    if image.is_null() || source.is_null() || width <= 0 || height <= 0 {
        return false;
    }
    let widget: gtk::Widget = from_glib_none(image);
    let image = match widget.downcast::<gtk::Image>() {
        Ok(image) => image,
        Err(_) => return false,
    };
    let source = cstr(source);
    if source.is_empty() {
        return false;
    }

    let spinner_widget: Option<gtk::Widget> = if spinner.is_null() {
        None
    } else {
        Some(from_glib_none(spinner))
    };
    let spinner_weak = spinner_widget.as_ref().map(|widget| widget.downgrade());

    clear_remote_binding(widget_key(&image));
    if !is_remote_url(&source) {
        // App pages/slides retain their own master pixbuf; do not cache a
        // second process-lifetime reference in the generic icon cache.
        let pixbuf = load_scaled_uncached(&source, width, height);
        let loaded = pixbuf.is_some();
        if let Some(pixbuf) = pixbuf {
            apply_image_pixbuf(&image, &pixbuf);
        }
        stop_and_hide_spinner(&spinner_weak);
        return loaded;
    }

    bind_remote_image_impl(
        &image,
        &source,
        width,
        height,
        RemoteSourceKind::Screenshot,
        spinner_weak,
    )
}

#[repr(C)]
pub struct LtGuiItemCardSpec {
    name: *const c_char,
    icon_path: *const c_char,
    icon_name: *const c_char,
    badge_path: *const c_char,
    bold: u8,
    removable: u8,
    checklist: u8,
    is_new: u8,
    category: u8,
    name_markup: *const c_char,
}

unsafe fn create_item_card_from_spec(
    spec: &LtGuiItemCardSpec,
    featured_height: i32,
) -> Option<gtk::EventBox> {
    let name = cstr(spec.name);
    let name_markup = cstr(spec.name_markup);
    let icon_path = cstr(spec.icon_path);
    let icon_name = cstr(spec.icon_name);
    let badge_path = cstr(spec.badge_path);
    let bold = spec.bold != 0;
    let removable = spec.removable != 0;
    let checklist = spec.checklist != 0;
    let is_new = spec.is_new != 0;
    let category = spec.category != 0;

    let row = gtk::Box::new(gtk::Orientation::Horizontal, 12);
    row.set_size_request(128, 52);
    row.set_hexpand(false);
    row.set_halign(gtk::Align::Fill);

    // Keep the removal control in every ordinary installable card so installed
    // state can be changed in place after a transaction. Categories can never be
    // removable, so do not create or reserve a removal-control slot for them.
    if !category {
        let remove_button = gtk::Button::from_icon_name(
            Some(&resolve_symbolic_icon("edit-delete-symbolic")),
            gtk::IconSize::Menu,
        );
        remove_button
            .style_context()
            .add_class("installed-card-remove-left");
        remove_button
            .style_context()
            .add_class("destructive-action");
        remove_button.set_size_request(24, 24);
        remove_button.set_relief(gtk::ReliefStyle::None);
        remove_button.set_can_focus(true);
        remove_button.set_widget_name("linuxtoys-native-remove");
        row.pack_start(&remove_button, false, false, 0);
        if removable {
            row.style_context().add_class("installed-card");
        } else {
            remove_button.set_no_show_all(true);
            remove_button.hide();
        }
    }

    if checklist {
        let check = gtk::CheckButton::new();
        check.set_can_focus(false);
        check.set_widget_name("linuxtoys-native-check");
        if !removable {
            check.set_margin_start(22);
        }
        row.pack_start(&check, false, false, 0);
    }

    let label = gtk::Label::new(Some(&name));
    label.set_widget_name("linuxtoys-native-name");
    if !removable && !checklist {
        if category {
            label.set_margin_end(46);
        } else {
            label.set_margin_start(22);
        }
    }
    if featured_height > 0 {
        // Featured ordinary cards live in a row-homogeneous Grid: one wrapping
        // name raises the minimum height of EVERY row, so the whole section's
        // geometry depended on which apps a reroll happened to pick. Fixed
        // height + single-line ellipsize keeps rows deterministic.
        label.set_line_wrap(false);
        label.set_ellipsize(gtk::pango::EllipsizeMode::End);
    } else {
        label.set_line_wrap(true);
    }
    label.set_justify(gtk::Justification::Center);
    label.set_halign(gtk::Align::Center);
    label.set_valign(gtk::Align::Center);
    label.set_max_width_chars(28);
    label.set_width_chars(4);
    label.set_hexpand(false);
    if name_markup.is_empty() {
        if bold {
            label.set_markup(&format!("<b>{}</b>", glib::markup_escape_text(&name)));
        } else {
            label.set_text(&name);
        }
    } else if bold {
        label.set_markup(&format!("<b>{name_markup}</b>"));
    } else {
        label.set_markup(&name_markup);
    }

    let icon = image(&icon_path, &icon_name, 38);
    icon.set_widget_name("linuxtoys-native-icon");
    icon.set_halign(gtk::Align::End);
    icon.set_valign(gtk::Align::Center);

    if category {
        // Mirror the ordinary card geometry: reserve the 38 px icon slot on the
        // left, keep its 20 px packing, and shift the old 22 px label compensation
        // to the right. The real category artwork is supplied by Python's
        // allocation-sized watermark layer.
        let slot = gtk::Box::new(gtk::Orientation::Horizontal, 0);
        slot.set_widget_name("linuxtoys-native-category-slot");
        slot.set_size_request(38, 38);
        slot.set_halign(gtk::Align::Start);
        slot.set_valign(gtk::Align::Center);
        row.pack_start(&slot, false, false, 20);
        row.pack_start(&label, true, true, 0);

        // Keep the image alive and discoverable for the common Python/native API,
        // but do not parent/show it on category cards.
        icon.set_no_show_all(true);
        icon.hide();
    } else {
        row.pack_start(&label, true, true, 0);
        row.pack_start(&icon, false, false, 20);
    }

    if category {
        row.set_hexpand(true);
        row.set_halign(gtk::Align::Fill);
    }

    let surface: gtk::Widget = if category {
        // Reproduce the former Python wrapper structurally: the painted card is
        // a GtkGrid, with an allocation-neutral drawing layer behind the original
        // foreground surface. Unlike GtkImage, DrawingArea has no pixbuf-derived
        // preferred size, so it cannot disturb FlowBox column sizing.
        let card_surface = gtk::Grid::new();
        card_surface.set_widget_name("linuxtoys-native-surface");
        card_surface.style_context().add_class("script-item");
        if is_new {
            card_surface.style_context().add_class("script-item-new");
        }
        card_surface.set_margin_top(4);
        card_surface.set_margin_start(4);
        card_surface.set_margin_end(4);

        let drawing = gtk::DrawingArea::new();
        drawing.set_widget_name("linuxtoys-native-category-watermark");

        // Draw into the parent window instead of creating an input-owning
        // GdkWindow over the whole category card. This preserves the GtkGrid
        // as the CSS-painted surface while letting the outer EventBox receive
        // pointer enter/leave events reliably.
        drawing.set_has_window(false);

        drawing.set_hexpand(true);
        drawing.set_vexpand(true);
        drawing.set_halign(gtk::Align::Fill);
        drawing.set_valign(gtk::Align::Fill);

        // Keep the Rust-built row hierarchy exactly as before, but strip the
        // paint role from this inner foreground container just as Python did.
        let foreground = gtk::Box::new(gtk::Orientation::Horizontal, 0);
        foreground.pack_start(&row, true, true, 0);
        foreground.set_hexpand(true);
        foreground.set_halign(gtk::Align::Fill);

        card_surface.attach(&drawing, 0, 0, 1, 1);
        card_surface.attach(&foreground, 0, 0, 1, 1);

        let surface_widget: gtk::Widget = card_surface.clone().upcast();
        register_category_watermark(&surface_widget, &drawing, icon_path.clone());
        surface_widget
    } else {
        let ordinary_surface = gtk::Box::new(gtk::Orientation::Horizontal, 0);
        ordinary_surface.pack_start(&row, true, true, 0);
        ordinary_surface.set_widget_name("linuxtoys-native-surface");
        ordinary_surface.style_context().add_class("script-item");
        if is_new {
            ordinary_surface
                .style_context()
                .add_class("script-item-new");
        }
        ordinary_surface.set_margin_top(4);
        ordinary_surface.set_margin_start(4);
        ordinary_surface.set_margin_end(4);
        ordinary_surface.upcast::<gtk::Widget>()
    };

    let overlay = gtk::Overlay::new();
    overlay.set_widget_name("linuxtoys-native-overlay");
    overlay.add(&surface);
    if !badge_path.is_empty() {
        if let Some(pixbuf) = load_scaled(&badge_path, 20, 20) {
            let badge = gtk::Image::from_pixbuf(Some(&pixbuf));
            badge.set_widget_name("linuxtoys-native-badge");
            badge.set_halign(gtk::Align::End);
            badge.set_valign(gtk::Align::Start);
            overlay.add_overlay(&badge);
        }
    }

    let event_box = gtk::EventBox::new();
    if featured_height > 0 {
        // Pin the card to the planner's row metric. Natural content height is
        // css-adjusted and content-dependent; the plan is the contract.
        event_box.set_size_request(128, featured_height);
    }
    event_box.add(&overlay);
    event_box.set_events(
        event_box.events()
            | gdk::EventMask::ENTER_NOTIFY_MASK
            | gdk::EventMask::LEAVE_NOTIFY_MASK
            | gdk::EventMask::BUTTON_PRESS_MASK
            | gdk::EventMask::BUTTON_RELEASE_MASK,
    );
    event_box.show_all();
    Some(event_box)
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_flowbox_add_item_cards(
    flowbox: *mut gtk::ffi::GtkWidget,
    specs: *const LtGuiItemCardSpec,
    count: usize,
) -> usize {
    ensure_gtk_initialized();

    if flowbox.is_null() || specs.is_null() {
        return 0;
    }

    let widget: gtk::Widget = from_glib_none(flowbox);
    let flowbox = match widget.downcast::<gtk::FlowBox>() {
        Ok(flowbox) => flowbox,
        Err(_) => return 0,
    };
    let specs = std::slice::from_raw_parts(specs, count);

    // Construct the whole batch before mutating the FlowBox. This keeps Python's
    // fallback safe: a failed native batch can never leave a partial prefix behind.
    let mut cards = Vec::with_capacity(count);
    for spec in specs {
        match create_item_card_from_spec(spec, 0) {
            Some(card) => cards.push(card),
            None => return 0,
        }
    }

    for card in cards {
        flowbox.add(&card);
    }
    count
}

#[repr(C)]
pub struct LtGuiSearchGroupSpec {
    category_name: *const c_char,
    show_header: u8,
    result_count: usize,
}

fn search_group_columns(viewport_width: i32, result_count: usize) -> u32 {
    if viewport_width <= 1 {
        return 2.min(result_count.max(1) as u32).max(1);
    }
    let usable_width = (viewport_width - 64).max(1);
    let columns_by_width = (usable_width / 144).max(1);
    let columns_by_count = (result_count as i32).clamp(1, 5);
    columns_by_width.min(columns_by_count).clamp(1, 5) as u32
}

#[no_mangle]
pub extern "C" fn lt_gui_search_viewport_capacity(width: i32, height: i32) -> usize {
    let width = width.max(1);
    let height = height.max(1);
    let columns = (((width - 64).max(1) + 16) / 148).clamp(1, 5);
    let rows = ((height + 67) / 68).max(1);
    columns.saturating_mul(rows) as usize
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_search_results_begin(root: *mut gtk::ffi::GtkWidget) -> bool {
    ensure_gtk_initialized();
    if root.is_null() {
        return false;
    }

    let widget: gtk::Widget = from_glib_none(root);
    let container = match widget.downcast::<gtk::Container>() {
        Ok(container) => container,
        Err(_) => return false,
    };

    for child in container.children() {
        container.remove(&child);
    }

    let results = gtk::Box::new(gtk::Orientation::Vertical, 0);
    results.set_widget_name("linuxtoys-search-results-container");
    results.set_margin_top(8);
    results.set_margin_bottom(4);
    container.add(&results);
    results.show();
    true
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_search_ensure_group(
    root: *mut gtk::ffi::GtkWidget,
    group_index: usize,
    spec: *const LtGuiSearchGroupSpec,
    viewport_width: i32,
) -> bool {
    ensure_gtk_initialized();
    if root.is_null() || spec.is_null() {
        return false;
    }

    let root_widget: gtk::Widget = from_glib_none(root);
    let results = match named_descendant(&root_widget, "linuxtoys-search-results-container")
        .and_then(|w| w.downcast::<gtk::Box>().ok())
    {
        Some(results) => results,
        None => return false,
    };

    let flowbox_name = format!("linuxtoys-search-group-{group_index}");
    if named_descendant(&root_widget, &flowbox_name).is_some() {
        return true;
    }

    let spec = &*spec;
    if spec.show_header != 0 {
        let header = gtk::Label::new(None);
        header.set_widget_name(&format!("linuxtoys-search-header-{group_index}"));
        header.set_markup(&format!(
            "<big><b>{}</b></big>",
            glib::markup_escape_text(&cstr(spec.category_name))
        ));
        header.set_halign(gtk::Align::Start);
        header.set_margin_top(12);
        header.set_margin_bottom(6);
        header.set_margin_start(32);
        header.style_context().add_class("title-2");
        results.pack_start(&header, false, false, 0);
        header.show();
    }

    let flowbox = gtk::FlowBox::new();
    flowbox.set_widget_name(&flowbox_name);
    flowbox.set_valign(gtk::Align::Start);
    flowbox.set_max_children_per_line(search_group_columns(viewport_width, spec.result_count));
    flowbox.set_activate_on_single_click(false);
    flowbox.set_selection_mode(gtk::SelectionMode::Single);
    flowbox.set_homogeneous(true);
    flowbox.set_margin_start(32);
    flowbox.set_margin_end(32);
    flowbox.set_margin_top(8);
    flowbox.set_margin_bottom(4);
    flowbox.set_column_spacing(16);
    flowbox.set_row_spacing(12);
    results.pack_start(&flowbox, false, false, 0);
    flowbox.show();
    true
}

#[repr(C)]
pub struct LtGuiFeaturedLargeCardSpec {
    name: *const c_char,
    description: *const c_char,
    icon_path: *const c_char,
    icon_name: *const c_char,
    badge_path: *const c_char,
    is_new: u8,
    height: i32,
    name_markup: *const c_char,
}

unsafe fn create_featured_large_card_from_spec(
    spec: &LtGuiFeaturedLargeCardSpec,
) -> Option<gtk::EventBox> {
    let name = cstr(spec.name);
    let name_markup = cstr(spec.name_markup);
    let description = cstr(spec.description);
    let icon_path = cstr(spec.icon_path);
    let icon_name = cstr(spec.icon_name);
    let badge_path = cstr(spec.badge_path);
    let outer_height = if spec.height > 0 { spec.height } else { 116 };

    let icon = image(&icon_path, &icon_name, 64);
    icon.set_widget_name("linuxtoys-native-icon");
    icon.set_halign(gtk::Align::Center);
    icon.set_valign(gtk::Align::Center);

    let name_label = gtk::Label::new(None);
    name_label.set_widget_name("linuxtoys-native-name");
    if name_markup.is_empty() {
        name_label.set_markup(&format!(
            "<span size=\"large\"><b>{}</b></span>",
            glib::markup_escape_text(&name)
        ));
    } else {
        name_label.set_markup(&format!("<span size=\"large\"><b>{name_markup}</b></span>"));
    }
    name_label.set_line_wrap(true);
    name_label.set_line_wrap_mode(gtk::pango::WrapMode::WordChar);
    name_label.set_lines(2);
    name_label.set_ellipsize(gtk::pango::EllipsizeMode::End);
    name_label.set_justify(gtk::Justification::Center);
    name_label.set_halign(gtk::Align::Center);
    name_label.set_valign(gtk::Align::Center);
    name_label.set_hexpand(false);

    let name_row = gtk::Box::new(gtk::Orientation::Horizontal, 0);
    name_row.set_halign(gtk::Align::Fill);
    name_row.set_hexpand(true);
    name_row.set_valign(gtk::Align::Center);

    let action_button = gtk::Button::from_icon_name(
        Some(&resolve_symbolic_icon("edit-delete-symbolic")),
        gtk::IconSize::Menu,
    );
    action_button.set_size_request(24, 24);
    action_button.set_relief(gtk::ReliefStyle::None);
    action_button.set_can_focus(true);
    action_button.set_valign(gtk::Align::Center);
    action_button.set_margin_start(6);
    action_button.set_widget_name("linuxtoys-native-remove");
    action_button
        .style_context()
        .add_class("linuxtoys-featured-card-action");
    action_button.set_no_show_all(true);
    action_button.hide();

    // Equal expandable spacers keep the name/action pair centered as a unit
    // while letting long names shrink and ellipsize inside the card.
    let leading_spacer = gtk::Box::new(gtk::Orientation::Horizontal, 0);
    leading_spacer.set_hexpand(true);
    let trailing_spacer = gtk::Box::new(gtk::Orientation::Horizontal, 0);
    trailing_spacer.set_hexpand(true);
    name_row.pack_start(&leading_spacer, true, true, 0);
    name_row.pack_start(&name_label, false, false, 0);
    name_row.pack_start(&action_button, false, false, 0);
    name_row.pack_start(&trailing_spacer, true, true, 0);

    let description_label = gtk::Label::new(None);
    description_label.set_widget_name("linuxtoys-native-description");
    description_label.set_markup(&format!(
        "<span>{}</span>",
        glib::markup_escape_text(&description)
    ));
    description_label.set_line_wrap(true);
    description_label.set_line_wrap_mode(gtk::pango::WrapMode::WordChar);
    description_label.set_ellipsize(gtk::pango::EllipsizeMode::End);
    description_label.set_lines(3);
    description_label.set_justify(gtk::Justification::Center);
    description_label.set_halign(gtk::Align::Fill);
    description_label.set_valign(gtk::Align::Center);
    description_label.set_hexpand(true);
    description_label.set_vexpand(true);
    description_label.style_context().add_class("dim-label");

    let text_box = gtk::Box::new(gtk::Orientation::Vertical, 6);
    text_box.set_hexpand(true);
    text_box.set_vexpand(true);
    text_box.set_valign(gtk::Align::Fill);
    text_box.pack_start(&name_row, true, true, 0);
    text_box.pack_start(&description_label, true, true, 0);

    let row = gtk::Box::new(gtk::Orientation::Horizontal, 16);
    row.set_margin_top(12);
    row.set_margin_bottom(12);
    row.set_margin_start(16);
    row.set_margin_end(16);
    // `outer_height` is the complete EventBox height. The row contributes 24 px
    // of vertical margins, the card surface another 4 px top margin, and the
    // script-item CSS border 2 px. Account for all three here so the large
    // card's natural request is exactly the height of two ordinary rows plus
    // the GtkGrid row spacing; any excess would stretch every homogeneous row.
    row.set_size_request(108, (outer_height - 30).max(1));
    row.pack_start(&icon, false, false, 0);
    row.pack_start(&text_box, true, true, 0);

    let surface = gtk::Box::new(gtk::Orientation::Horizontal, 0);
    surface.set_widget_name("linuxtoys-native-surface");
    surface.style_context().add_class("script-item");
    if spec.is_new != 0 {
        surface.style_context().add_class("script-item-new");
    }
    surface.set_margin_top(4);
    surface.set_margin_start(4);
    surface.set_margin_end(4);
    surface.pack_start(&row, true, true, 0);

    let overlay = gtk::Overlay::new();
    overlay.set_widget_name("linuxtoys-native-overlay");
    overlay.add(&surface);
    if !badge_path.is_empty() {
        if let Some(pixbuf) = load_scaled(&badge_path, 20, 20) {
            let badge = gtk::Image::from_pixbuf(Some(&pixbuf));
            badge.set_widget_name("linuxtoys-native-badge");
            badge.set_halign(gtk::Align::End);
            badge.set_valign(gtk::Align::Start);
            overlay.add_overlay(&badge);
        }
    }

    let event_box = gtk::EventBox::new();
    event_box.set_size_request(128, outer_height);
    event_box.add(&overlay);
    event_box.set_events(
        event_box.events()
            | gdk::EventMask::ENTER_NOTIFY_MASK
            | gdk::EventMask::LEAVE_NOTIFY_MASK
            | gdk::EventMask::BUTTON_PRESS_MASK
            | gdk::EventMask::BUTTON_RELEASE_MASK,
    );
    event_box.show_all();
    Some(event_box)
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_grid_attach_featured_large_card(
    grid: *mut gtk::ffi::GtkWidget,
    spec: *const LtGuiFeaturedLargeCardSpec,
    column: i32,
    row: i32,
) -> bool {
    ensure_gtk_initialized();
    if grid.is_null() || spec.is_null() {
        return false;
    }
    let widget: gtk::Widget = from_glib_none(grid);
    let grid = match widget.downcast::<gtk::Grid>() {
        Ok(grid) => grid,
        Err(_) => return false,
    };
    let card = match create_featured_large_card_from_spec(&*spec) {
        Some(card) => card,
        None => return false,
    };
    grid.attach(&card, column, row, 1, 2);
    true
}

#[repr(C)]
pub struct LtGuiGridPosition {
    column: i32,
    row: i32,
}

fn named_descendant(root: &gtk::Widget, name: &str) -> Option<gtk::Widget> {
    if root.widget_name().as_str() == name {
        return Some(root.clone());
    }
    if let Ok(container) = root.clone().downcast::<gtk::Container>() {
        for child in container.children() {
            if let Some(found) = named_descendant(&child, name) {
                return Some(found);
            }
        }
    }
    None
}

struct ItemCardTargets {
    label: Option<gtk::Label>,
    icon: Option<gtk::Image>,
    surface: Option<gtk::Widget>,
    overlay: Option<gtk::Overlay>,
    badge: Option<gtk::Widget>,
}

fn find_item_card_targets(root: &gtk::Widget) -> ItemCardTargets {
    let mut found = ItemCardTargets {
        label: None,
        icon: None,
        surface: None,
        overlay: None,
        badge: None,
    };
    let mut stack = vec![root.clone()];
    while let Some(widget) = stack.pop() {
        match widget.widget_name().as_str() {
            "linuxtoys-native-name" if found.label.is_none() => {
                found.label = widget.clone().downcast::<gtk::Label>().ok();
            }
            "linuxtoys-native-icon" if found.icon.is_none() => {
                found.icon = widget.clone().downcast::<gtk::Image>().ok();
            }
            "linuxtoys-native-surface" if found.surface.is_none() => {
                found.surface = Some(widget.clone());
            }
            "linuxtoys-native-overlay" if found.overlay.is_none() => {
                found.overlay = widget.clone().downcast::<gtk::Overlay>().ok();
            }
            "linuxtoys-native-badge" if found.badge.is_none() => {
                found.badge = Some(widget.clone());
            }
            _ => {}
        }
        if let Ok(container) = widget.downcast::<gtk::Container>() {
            let children = container.children();
            stack.reserve(children.len());
            stack.extend(children.into_iter().rev());
        }
    }
    found
}

unsafe fn update_item_card_from_spec(event_box: &gtk::EventBox, spec: &LtGuiItemCardSpec) -> bool {
    // Featured ordinary cards never use checklist/remove controls. Refuse a
    // structural role change rather than trying to mutate the widget hierarchy.
    if spec.removable != 0 || spec.checklist != 0 {
        return false;
    }

    let root: gtk::Widget = event_box.clone().upcast();
    let targets = find_item_card_targets(&root);
    let (Some(label), Some(icon), Some(surface), Some(overlay)) = (
        targets.label,
        targets.icon,
        targets.surface,
        targets.overlay,
    ) else {
        return false;
    };

    let name = cstr(spec.name);
    let name_markup = cstr(spec.name_markup);
    let icon_path = cstr(spec.icon_path);
    let icon_name = cstr(spec.icon_name);
    let badge_path = cstr(spec.badge_path);

    if name_markup.is_empty() {
        if spec.bold != 0 {
            label.set_markup(&format!("<b>{}</b>", glib::markup_escape_text(&name)));
        } else {
            label.set_text(&name);
        }
    } else if spec.bold != 0 {
        label.set_markup(&format!("<b>{name_markup}</b>"));
    } else {
        label.set_markup(&name_markup);
    }

    set_image_source(&icon, &icon_path, &icon_name, 38);

    let style = surface.style_context();
    if spec.is_new != 0 {
        style.add_class("script-item-new");
    } else {
        style.remove_class("script-item-new");
    }

    if let Some(old_badge) = targets.badge {
        overlay.remove(&old_badge);
    }
    if !badge_path.is_empty() {
        if let Some(pixbuf) = load_scaled(&badge_path, 20, 20) {
            let badge = gtk::Image::from_pixbuf(Some(&pixbuf));
            badge.set_widget_name("linuxtoys-native-badge");
            badge.set_halign(gtk::Align::End);
            badge.set_valign(gtk::Align::Start);
            overlay.add_overlay(&badge);
            badge.show();
        }
    }

    true
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_grid_attach_item_cards(
    grid: *mut gtk::ffi::GtkWidget,
    specs: *const LtGuiItemCardSpec,
    positions: *const LtGuiGridPosition,
    count: usize,
    featured_height: i32,
) -> usize {
    ensure_gtk_initialized();

    if grid.is_null() || specs.is_null() || positions.is_null() {
        return 0;
    }

    let widget: gtk::Widget = from_glib_none(grid);
    let grid = match widget.downcast::<gtk::Grid>() {
        Ok(grid) => grid,
        Err(_) => return 0,
    };
    let specs = std::slice::from_raw_parts(specs, count);
    let positions = std::slice::from_raw_parts(positions, count);

    let mut cards = Vec::with_capacity(count);
    for spec in specs {
        match create_item_card_from_spec(spec, featured_height) {
            Some(card) => cards.push(card),
            None => return 0,
        }
    }

    for (card, position) in cards.into_iter().zip(positions.iter()) {
        grid.attach(&card, position.column, position.row, 1, 1);
    }
    count
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_update_item_card(
    card: *mut gtk::ffi::GtkWidget,
    spec: *const LtGuiItemCardSpec,
) -> bool {
    ensure_gtk_initialized();

    if card.is_null() || spec.is_null() {
        return false;
    }

    let widget: gtk::Widget = from_glib_none(card);
    let event_box = match widget.downcast::<gtk::EventBox>() {
        Ok(event_box) => event_box,
        Err(_) => return false,
    };
    update_item_card_from_spec(&event_box, &*spec)
}

#[repr(C)]
pub struct LtGuiInfosHeadSpec {
    execute_label: *const c_char,
    remove_label: *const c_char,
    report_label: *const c_char,
    show_terminal_controls: u8,
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_populate_infos_head(
    root: *mut gtk::ffi::GtkWidget,
    spec: *const LtGuiInfosHeadSpec,
) -> bool {
    ensure_gtk_initialized();

    if root.is_null() || spec.is_null() {
        return false;
    }

    let widget: gtk::Widget = from_glib_none(root);
    let root = match widget.downcast::<gtk::Box>() {
        Ok(root) => root,
        Err(_) => return false,
    };
    let spec = &*spec;

    let infos = gtk::Box::new(gtk::Orientation::Vertical, 4);
    infos.set_widget_name("linuxtoys-infos-vbox");

    let name = gtk::Label::new(None);
    name.set_widget_name("linuxtoys-infos-name");
    name.set_halign(gtk::Align::Start);

    let description = gtk::Label::new(None);
    description.set_widget_name("linuxtoys-infos-description");
    description.set_halign(gtk::Align::Start);
    description.set_xalign(0.0);
    description.set_line_wrap(true);
    description.set_line_wrap_mode(gtk::pango::WrapMode::WordChar);

    let repository = gtk::Label::new(None);
    repository.set_widget_name("linuxtoys-infos-repository");
    repository.set_halign(gtk::Align::Start);

    let header = gtk::Box::new(gtk::Orientation::Horizontal, 12);
    header.set_widget_name("linuxtoys-infos-header");
    header.set_margin_start(32);
    header.set_margin_top(12);
    header.set_margin_end(32);
    header.set_margin_bottom(5);

    let icon = gtk::Image::new();
    icon.set_widget_name("linuxtoys-infos-icon");
    icon.set_margin_end(20);
    header.pack_start(&icon, false, false, 0);

    infos.pack_start(&name, false, false, 0);
    infos.pack_start(&description, false, false, 0);
    infos.pack_start(&repository, false, false, 0);
    header.pack_start(&infos, true, true, 0);
    root.pack_start(&header, false, false, 0);

    let controls = gtk::Box::new(gtk::Orientation::Horizontal, 12);
    controls.set_widget_name("linuxtoys-infos-controls");

    let run = gtk::Button::with_label(&cstr(spec.execute_label));
    run.set_widget_name("linuxtoys-infos-run");
    run.set_image(Some(&gtk::Image::from_icon_name(
        Some(&resolve_symbolic_icon("emblem-system-symbolic")),
        gtk::IconSize::Button,
    )));
    run.set_halign(gtk::Align::Start);
    run.set_size_request(125, 35);

    let remove = gtk::Button::with_label(&cstr(spec.remove_label));
    remove.set_widget_name("linuxtoys-infos-remove");
    remove.set_image(Some(&gtk::Image::from_icon_name(
        Some(&resolve_symbolic_icon("edit-delete-symbolic")),
        gtk::IconSize::Button,
    )));
    remove.set_halign(gtk::Align::Start);
    remove.set_size_request(125, 35);

    let report = gtk::Button::with_label(&cstr(spec.report_label));
    report.set_widget_name("linuxtoys-infos-report");
    report.set_image(Some(&gtk::Image::from_icon_name(
        Some(&resolve_symbolic_icon("dialog-warning-symbolic")),
        gtk::IconSize::Button,
    )));
    report.set_halign(gtk::Align::Start);
    report.set_size_request(150, 35);

    let progress = gtk::ProgressBar::new();
    progress.set_widget_name("linuxtoys-infos-progress");
    progress.set_show_text(true);
    progress.set_fraction(0.0);

    controls.pack_start(&run, false, false, 0);
    controls.pack_start(&remove, false, false, 0);
    controls.pack_start(&report, false, false, 0);
    controls.pack_start(&progress, true, true, 0);

    // Keep the controls parented even for app-page headers so Python can safely
    // reacquire the complete InfosHead API through the widget tree.  no-show-all
    // preserves the old show_terminal_controls=False behavior without leaving
    // Rust-owned, unparented widgets that the bridge cannot recover.
    infos.pack_start(&controls, false, false, 10);
    if spec.show_terminal_controls == 0 {
        controls.set_no_show_all(true);
        controls.hide();
    }

    true
}

#[repr(C)]
pub struct LtGuiAppPageHeaderSpec {
    aggregate_markup: *const c_char,
    install_label: *const c_char,
    open_label: *const c_char,
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_populate_app_page_header(
    overlay: *mut gtk::ffi::GtkWidget,
    infos_box: *mut gtk::ffi::GtkWidget,
    repo_label: *mut gtk::ffi::GtkWidget,
    spec: *const LtGuiAppPageHeaderSpec,
    show_aggregate: u8,
    show_rating: u8,
) -> bool {
    ensure_gtk_initialized();

    if overlay.is_null() || infos_box.is_null() || repo_label.is_null() || spec.is_null() {
        return false;
    }

    let overlay_widget: gtk::Widget = from_glib_none(overlay);
    let overlay = match overlay_widget.downcast::<gtk::Overlay>() {
        Ok(value) => value,
        Err(_) => return false,
    };
    let infos_widget: gtk::Widget = from_glib_none(infos_box);
    let infos = match infos_widget.downcast::<gtk::Box>() {
        Ok(value) => value,
        Err(_) => return false,
    };
    let repo_widget: gtk::Widget = from_glib_none(repo_label);
    let repo = match repo_widget.downcast::<gtk::Label>() {
        Ok(value) => value,
        Err(_) => return false,
    };
    let spec = &*spec;

    if show_rating != 0 {
        // The aggregate rating and the review action share the top-right
        // summary so the review control lives where the rating already was.
        let summary = gtk::Box::new(gtk::Orientation::Horizontal, 8);
        summary.set_widget_name("linuxtoys-app-rating-summary");
        summary.set_halign(gtk::Align::End);
        summary.set_valign(gtk::Align::Start);
        summary.set_margin_top(16);
        summary.set_margin_end(32);

        if show_aggregate != 0 {
            let aggregate = gtk::Label::new(None);
            aggregate.set_widget_name("linuxtoys-app-aggregate-rating");
            aggregate.set_markup(&cstr(spec.aggregate_markup));
            aggregate.set_valign(gtk::Align::Center);
            aggregate.set_selectable(false);
            aggregate.set_can_focus(false);
            summary.pack_start(&aggregate, false, false, 0);
        }

        let rating_select = gtk::ComboBoxText::new();
        rating_select.set_widget_name("linuxtoys-app-rating-select");
        rating_select.set_valign(gtk::Align::Center);
        rating_select.set_tooltip_text(Some("Review"));
        for stars in 1..=5 {
            let label = format!("★ {stars}");
            rating_select.append(Some(&stars.to_string()), &label);
        }
        rating_select.set_active(None);
        rating_select.set_no_show_all(true);
        rating_select.hide();
        summary.pack_start(&rating_select, false, false, 0);
        overlay.add_overlay(&summary);

        if let Some(parent) = repo.parent() {
            if let Ok(container) = parent.downcast::<gtk::Container>() {
                container.remove(&repo);
            }
        }

        let row = gtk::Box::new(gtk::Orientation::Horizontal, 12);
        row.set_widget_name("linuxtoys-app-repository-rating-row");
        row.set_hexpand(true);
        row.set_halign(gtk::Align::Fill);
        row.set_valign(gtk::Align::Center);
        row.pack_start(&repo, false, false, 0);

        let spacer = gtk::Box::new(gtk::Orientation::Horizontal, 0);
        spacer.set_hexpand(true);
        row.pack_start(&spacer, true, true, 0);

        let rating = gtk::Box::new(gtk::Orientation::Horizontal, 0);
        rating.set_widget_name("linuxtoys-app-rating-control");
        rating.set_halign(gtk::Align::End);
        rating.set_valign(gtk::Align::Center);

        let provider = RATING_CSS_PROVIDER.with(|slot| {
            let mut slot = slot.borrow_mut();
            if slot.is_none() {
                let provider = gtk::CssProvider::new();
                let _ = provider.load_from_data(
                    b"button { min-width: 20px; min-height: 20px; padding: 1px 3px; margin: 0; }",
                );
                *slot = Some(provider);
            }
            slot.as_ref().unwrap().clone()
        });

        for stars in 1..=5 {
            let button = gtk::Button::with_label("☆");
            button.set_widget_name(&format!("linuxtoys-app-rating-{stars}"));
            button.set_relief(gtk::ReliefStyle::None);
            button.set_can_focus(false);
            button.set_size_request(24, 24);
            button
                .style_context()
                .add_provider(&provider, gtk::STYLE_PROVIDER_PRIORITY_APPLICATION);
            rating.pack_start(&button, false, false, 0);
        }

        row.pack_end(&rating, false, false, 0);
        infos.pack_start(&row, false, false, 0);
        infos.reorder_child(&row, 3);
    }

    let controls = gtk::Box::new(gtk::Orientation::Horizontal, 12);
    controls.set_widget_name("linuxtoys-app-actions");
    controls.set_hexpand(true);

    let install = gtk::Button::with_label(&cstr(spec.install_label));
    install.set_widget_name("linuxtoys-app-install");
    install.set_image(Some(&gtk::Image::from_icon_name(
        Some(&resolve_symbolic_icon("emblem-system-symbolic")),
        gtk::IconSize::Button,
    )));
    install.set_size_request(125, 35);
    controls.pack_start(&install, false, false, 0);

    let open = gtk::Button::new();
    open.set_widget_name("linuxtoys-app-open");

    // Use an explicit child instead of Button::set_label() + set_image().
    // This keeps the icon visible consistently across GTK3 themes and matches
    // the Python _set_action_button_content() presentation.
    let open_content = gtk::Box::new(gtk::Orientation::Horizontal, 6);
    open_content.set_halign(gtk::Align::Center);
    open_content.set_valign(gtk::Align::Center);
    open_content.set_margin_start(8);
    open_content.set_margin_end(8);

    let open_icon = gtk::Image::from_icon_name(
        Some(&resolve_symbolic_icon("media-playback-start-symbolic")),
        gtk::IconSize::Button,
    );
    let open_label = gtk::Label::new(Some(&cstr(spec.open_label)));
    open_content.pack_start(&open_icon, false, false, 0);
    open_content.pack_start(&open_label, false, false, 0);
    open.add(&open_content);

    open.set_no_show_all(true);
    open.hide();
    controls.pack_start(&open, false, false, 0);

    infos.pack_start(&controls, false, false, 10);
    true
}

#[repr(C)]
pub struct LtGuiListRowSpec {
    key: *const c_char,
    name: *const c_char,
    secondary: *const c_char,
    icon_path: *const c_char,
    icon_name: *const c_char,
    status_icon: *const c_char,
    action_tooltip: *const c_char,
    secondary_visible: u8,
    spinner: u8,
    launch: u8,
    destructive_action: u8,
    action_kind: u8,
    embedded: u8,
}

unsafe fn create_list_row_from_spec(spec: &LtGuiListRowSpec) -> gtk::Box {
    let key = cstr(spec.key);
    let name_text = cstr(spec.name);
    let secondary_text = cstr(spec.secondary);
    let icon_path = cstr(spec.icon_path);
    let icon_name = cstr(spec.icon_name);
    let status_icon = cstr(spec.status_icon);
    let action_tooltip = cstr(spec.action_tooltip);

    let outer = gtk::Box::new(gtk::Orientation::Horizontal, 12);
    outer.set_widget_name(&format!("linuxtoys-list-row-{key}"));
    outer.style_context().add_class("queue-item");
    outer.set_margin_top(2);
    outer.set_margin_bottom(2);

    let icon = image(&icon_path, &icon_name, 38);
    icon.set_widget_name("linuxtoys-list-row-icon");
    outer.pack_start(&icon, false, false, 12);

    let text = gtk::Box::new(gtk::Orientation::Vertical, 2);
    text.set_widget_name("linuxtoys-list-row-text");
    text.set_valign(gtk::Align::Center);

    let name = gtk::Label::new(None);
    name.set_widget_name("linuxtoys-list-row-name");
    name.set_markup(&format!("<b>{}</b>", glib::markup_escape_text(&name_text)));
    name.set_halign(gtk::Align::Start);
    name.set_valign(gtk::Align::Center);
    if spec.embedded != 0 {
        name.set_ellipsize(gtk::pango::EllipsizeMode::End);
        name.set_single_line_mode(true);
        name.set_hexpand(true);
        name.set_halign(gtk::Align::Fill);
        name.set_xalign(0.0);
        text.set_hexpand(true);
    }
    text.pack_start(&name, false, false, 0);

    let secondary = gtk::Label::new(Some(&secondary_text));
    secondary.set_widget_name("linuxtoys-list-row-secondary");
    secondary.set_halign(gtk::Align::Start);
    if spec.embedded != 0 {
        secondary.set_ellipsize(gtk::pango::EllipsizeMode::End);
        secondary.set_single_line_mode(true);
        secondary.set_hexpand(true);
        secondary.set_halign(gtk::Align::Fill);
        secondary.set_xalign(0.0);
    }
    secondary.style_context().add_class("dim-label");
    if spec.secondary_visible == 0 {
        secondary.set_no_show_all(true);
        secondary.hide();
    }
    text.pack_start(&secondary, false, false, 0);
    outer.pack_start(&text, true, true, 0);

    if spec.spinner != 0 {
        let indicator = gtk::Spinner::new();
        indicator.set_widget_name("linuxtoys-list-row-status");
        indicator.set_size_request(16, 16);
        indicator.set_halign(gtk::Align::Center);
        indicator.set_valign(gtk::Align::Center);
        indicator.start();

        // Keep status indicators in the same button-sized slot used by the
        // ordinary action icons so running rows do not shift horizontally.
        let slot = gtk::Box::new(gtk::Orientation::Horizontal, 0);
        slot.set_widget_name("linuxtoys-list-row-status-slot");
        slot.set_size_request(34, 34);
        slot.set_halign(gtk::Align::Center);
        slot.set_valign(gtk::Align::Center);
        slot.pack_start(&indicator, true, true, 0);
        outer.pack_start(&slot, false, false, 4);
    } else if !status_icon.is_empty() {
        let indicator = gtk::Image::from_icon_name(
            Some(&resolve_symbolic_icon(&status_icon)),
            gtk::IconSize::Button,
        );
        indicator.set_widget_name("linuxtoys-list-row-status");
        indicator.set_halign(gtk::Align::Center);
        indicator.set_valign(gtk::Align::Center);

        let slot = gtk::Box::new(gtk::Orientation::Horizontal, 0);
        slot.set_widget_name("linuxtoys-list-row-status-slot");
        slot.set_size_request(34, 34);
        slot.set_halign(gtk::Align::Center);
        slot.set_valign(gtk::Align::Center);
        slot.pack_start(&indicator, true, true, 0);
        outer.pack_start(&slot, false, false, 4);
    }

    if spec.launch != 0 {
        let launch = gtk::Button::from_icon_name(
            Some(&resolve_symbolic_icon("media-playback-start-symbolic")),
            gtk::IconSize::Button,
        );
        launch.set_widget_name("linuxtoys-list-row-launch");
        launch.set_relief(gtk::ReliefStyle::None);
        outer.pack_start(&launch, false, false, 0);
    }

    if spec.action_kind != 0 {
        let icon_name = resolve_symbolic_icon(if spec.destructive_action != 0 {
            "edit-delete-symbolic"
        } else if spec.action_kind == 3 {
            "list-add-symbolic"
        } else {
            "process-stop-symbolic"
        });
        let action = gtk::Button::from_icon_name(Some(&icon_name), gtk::IconSize::Button);
        action.set_widget_name("linuxtoys-list-row-action");
        action.set_relief(gtk::ReliefStyle::None);
        if !action_tooltip.is_empty() {
            action.set_tooltip_text(Some(&action_tooltip));
        }
        if spec.destructive_action != 0 {
            action.style_context().add_class("destructive-action");
            action.style_context().add_class("queue-remove");
        }
        outer.pack_start(&action, false, false, 4);
    }

    outer.show_all();
    outer
}

struct ListRowTargets {
    name: Option<gtk::Label>,
    secondary: Option<gtk::Label>,
    text: Option<gtk::Box>,
    status_slot: Option<gtk::Widget>,
    status: Option<gtk::Widget>,
    launch: Option<gtk::Widget>,
    action: Option<gtk::Widget>,
}

fn find_list_row_targets(root: &gtk::Widget) -> ListRowTargets {
    let mut found = ListRowTargets {
        name: None,
        secondary: None,
        text: None,
        status_slot: None,
        status: None,
        launch: None,
        action: None,
    };
    let mut stack = vec![root.clone()];
    while let Some(widget) = stack.pop() {
        match widget.widget_name().as_str() {
            "linuxtoys-list-row-name" if found.name.is_none() => {
                found.name = widget.clone().downcast::<gtk::Label>().ok();
            }
            "linuxtoys-list-row-secondary" if found.secondary.is_none() => {
                found.secondary = widget.clone().downcast::<gtk::Label>().ok();
            }
            "linuxtoys-list-row-text" if found.text.is_none() => {
                found.text = widget.clone().downcast::<gtk::Box>().ok();
            }
            "linuxtoys-list-row-status-slot" if found.status_slot.is_none() => {
                found.status_slot = Some(widget.clone());
            }
            "linuxtoys-list-row-status" if found.status.is_none() => {
                found.status = Some(widget.clone());
            }
            "linuxtoys-list-row-launch" if found.launch.is_none() => {
                found.launch = Some(widget.clone());
            }
            "linuxtoys-list-row-action" if found.action.is_none() => {
                found.action = Some(widget.clone());
            }
            _ => {}
        }
        if let Ok(container) = widget.downcast::<gtk::Container>() {
            let children = container.children();
            stack.reserve(children.len());
            stack.extend(children.into_iter().rev());
        }
    }
    found
}

unsafe fn update_list_row_from_spec(row: &gtk::Box, spec: &LtGuiListRowSpec) -> bool {
    let root: gtk::Widget = row.clone().upcast();
    let targets = find_list_row_targets(&root);
    let (Some(name), Some(secondary)) = (targets.name, targets.secondary) else {
        return false;
    };

    let name_text = cstr(spec.name);
    let secondary_text = cstr(spec.secondary);
    name.set_markup(&format!("<b>{}</b>", glib::markup_escape_text(&name_text)));
    secondary.set_text(&secondary_text);

    let embedded = spec.embedded != 0;
    name.set_ellipsize(if embedded {
        gtk::pango::EllipsizeMode::End
    } else {
        gtk::pango::EllipsizeMode::None
    });
    name.set_single_line_mode(embedded);
    name.set_hexpand(embedded);
    name.set_halign(if embedded {
        gtk::Align::Fill
    } else {
        gtk::Align::Start
    });
    name.set_xalign(0.0);
    secondary.set_ellipsize(if embedded {
        gtk::pango::EllipsizeMode::End
    } else {
        gtk::pango::EllipsizeMode::None
    });
    secondary.set_single_line_mode(embedded);
    secondary.set_hexpand(embedded);
    secondary.set_halign(if embedded {
        gtk::Align::Fill
    } else {
        gtk::Align::Start
    });
    secondary.set_xalign(0.0);
    if let Some(text) = targets.text {
        text.set_hexpand(embedded);
    }

    if spec.secondary_visible != 0 {
        secondary.set_no_show_all(false);
        secondary.show();
    } else {
        secondary.set_no_show_all(true);
        secondary.hide();
    }

    // Status indicator changes between GtkSpinner and GtkImage. Replace its
    // complete fixed-size slot so both roles retain identical geometry.
    if let Some(old) = targets.status_slot {
        row.remove(&old);
    } else if let Some(old) = targets.status {
        // Compatibility with rows created by an older version of this code.
        row.remove(&old);
    }
    if spec.spinner != 0 {
        let indicator = gtk::Spinner::new();
        indicator.set_widget_name("linuxtoys-list-row-status");
        indicator.set_size_request(16, 16);
        indicator.set_halign(gtk::Align::Center);
        indicator.set_valign(gtk::Align::Center);
        indicator.start();

        let slot = gtk::Box::new(gtk::Orientation::Horizontal, 0);
        slot.set_widget_name("linuxtoys-list-row-status-slot");
        slot.set_size_request(34, 34);
        slot.set_halign(gtk::Align::Center);
        slot.set_valign(gtk::Align::Center);
        slot.pack_start(&indicator, true, true, 0);
        row.pack_start(&slot, false, false, 4);
        row.reorder_child(&slot, 2);
        slot.show_all();
    } else {
        let status_icon = cstr(spec.status_icon);
        if !status_icon.is_empty() {
            let indicator = gtk::Image::from_icon_name(
                Some(&resolve_symbolic_icon(&status_icon)),
                gtk::IconSize::Button,
            );
            indicator.set_widget_name("linuxtoys-list-row-status");
            indicator.set_halign(gtk::Align::Center);
            indicator.set_valign(gtk::Align::Center);

            let slot = gtk::Box::new(gtk::Orientation::Horizontal, 0);
            slot.set_widget_name("linuxtoys-list-row-status-slot");
            slot.set_size_request(34, 34);
            slot.set_halign(gtk::Align::Center);
            slot.set_valign(gtk::Align::Center);
            slot.pack_start(&indicator, true, true, 0);
            row.pack_start(&slot, false, false, 4);
            row.reorder_child(&slot, 2);
            slot.show_all();
        }
    }

    // Launch role can also change as installed-state metadata is refreshed.
    if let Some(old) = targets.launch {
        row.remove(&old);
    }
    if spec.launch != 0 {
        let launch = gtk::Button::from_icon_name(
            Some(&resolve_symbolic_icon("media-playback-start-symbolic")),
            gtk::IconSize::Button,
        );
        launch.set_widget_name("linuxtoys-list-row-launch");
        launch.set_relief(gtk::ReliefStyle::None);
        row.pack_end(&launch, false, false, 0);
        launch.show_all();
    }

    // Queue action role may appear/disappear or switch Cancel -> Remove.
    if let Some(old) = targets.action {
        row.remove(&old);
    }
    if spec.action_kind != 0 {
        let action_icon = resolve_symbolic_icon(if spec.destructive_action != 0 {
            "edit-delete-symbolic"
        } else if spec.action_kind == 3 {
            "list-add-symbolic"
        } else {
            "process-stop-symbolic"
        });
        let action = gtk::Button::from_icon_name(Some(&action_icon), gtk::IconSize::Button);
        action.set_widget_name("linuxtoys-list-row-action");
        action.set_relief(gtk::ReliefStyle::None);
        let tooltip = cstr(spec.action_tooltip);
        if !tooltip.is_empty() {
            action.set_tooltip_text(Some(&tooltip));
        }
        if spec.destructive_action != 0 {
            action.style_context().add_class("destructive-action");
            action.style_context().add_class("queue-remove");
        }
        row.pack_end(&action, false, false, 4);
        action.show_all();
    }

    true
}

fn clear_list_container(container: &gtk::Box) {
    for child in container.children() {
        container.remove(&child);
        // gtk3-rs marks WidgetExtManual::destroy() unsafe because callers must
        // ensure the widget is no longer used. It has just been detached from
        // this dedicated native list container and is not retained here.
        unsafe {
            child.destroy();
        }
    }
}

fn list_state_widget(container: &gtk::Box, state_kind: u8, empty_text: &str) {
    clear_list_container(container);
    match state_kind {
        1 => {
            let spinner = gtk::Spinner::new();
            spinner.set_widget_name("linuxtoys-list-state-loading");
            spinner.start();
            spinner.set_halign(gtk::Align::Center);
            spinner.set_margin_top(24);
            container.pack_start(&spinner, false, false, 0);
            spinner.show();
        }
        2 => {
            let label = gtk::Label::new(Some(empty_text));
            label.set_widget_name("linuxtoys-list-state-empty");
            label.style_context().add_class("dim-label");
            label.set_margin_top(24);
            container.pack_start(&label, false, false, 0);
            label.show();
        }
        _ => {}
    }
}

#[repr(C)]
pub struct LtGuiSidebarEntrySpec {
    key: *const c_char,
    label: *const c_char,
    icon_path: *const c_char,
    icon_name: *const c_char,
    depth: u32,
    has_children: bool,
    expanded: bool,
}

/// Build the retractable category sidebar rows in one native call.
///
/// Returns the number of rows created. Rows are named
/// "linuxtoys-sidebar-row-<key>" so the Python side can wire click handlers
/// after the batch construction.
#[no_mangle]
pub unsafe extern "C" fn lt_gui_build_sidebar(
    container: *mut gtk::ffi::GtkWidget,
    specs: *const LtGuiSidebarEntrySpec,
    count: usize,
) -> usize {
    ensure_gtk_initialized();
    if container.is_null() || (specs.is_null() && count > 0) {
        return 0;
    }
    let container_w: gtk::Widget = from_glib_none(container);
    let container = match container_w.downcast::<gtk::Box>() {
        Ok(v) => v,
        Err(_) => return 0,
    };

    let mut built = 0usize;
    for index in 0..count {
        let spec = &*specs.add(index);
        let key = cstr(spec.key);
        let label_text = cstr(spec.label);
        let icon_path = cstr(spec.icon_path);
        let icon_name = cstr(spec.icon_name);

        // The row itself is a Box.  Action and disclosure are sibling buttons:
        // GTK buttons must not be nested if they are expected to activate
        // independently.
        let row = gtk::Box::new(gtk::Orientation::Horizontal, 0);
        row.set_widget_name(&format!("linuxtoys-sidebar-row-{key}"));
        row.set_halign(gtk::Align::Fill);
        row.set_margin_start(6 + 14 * spec.depth as i32);

        let action = gtk::Button::new();
        action.set_widget_name(&format!("linuxtoys-sidebar-action-{key}"));
        action.set_relief(gtk::ReliefStyle::None);
        action.set_halign(gtk::Align::Fill);
        action.set_hexpand(true);
        let style = action.style_context();
        style.add_class("linuxtoys-sidebar-row");
        if spec.depth == 0 {
            style.add_class("linuxtoys-sidebar-row-top");
        }

        let inner = gtk::Box::new(gtk::Orientation::Horizontal, 10);
        inner.set_valign(gtk::Align::Center);
        let icon = image(&icon_path, &icon_name, 18);
        icon.set_valign(gtk::Align::Center);
        inner.pack_start(&icon, false, false, 0);
        let label = gtk::Label::new(Some(&label_text));
        label.set_halign(gtk::Align::Start);
        label.set_hexpand(true);
        label.set_ellipsize(gtk::pango::EllipsizeMode::End);
        label.set_max_width_chars(22);
        inner.pack_start(&label, true, true, 0);
        action.add(&inner);
        row.pack_start(&action, true, true, 0);

        if spec.has_children {
            let toggle = gtk::Button::new();
            toggle.set_widget_name(&format!("linuxtoys-sidebar-toggle-{key}"));
            toggle.set_relief(gtk::ReliefStyle::None);
            toggle.set_valign(gtk::Align::Fill);
            toggle.style_context().add_class("linuxtoys-sidebar-toggle");
            let arrow = gtk::Image::from_icon_name(
                Some(&resolve_symbolic_icon(if spec.expanded {
                    "pan-down-symbolic"
                } else {
                    "pan-end-symbolic"
                })),
                gtk::IconSize::Menu,
            );
            toggle.set_image(Some(&arrow));
            row.pack_end(&toggle, false, false, 0);
        }

        container.pack_start(&row, false, false, 0);
        row.show_all();
        built += 1;
    }
    built
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_reconcile_list_rows(
    container: *mut gtk::ffi::GtkWidget,
    specs: *const LtGuiListRowSpec,
    count: usize,
    state_kind: u8,
    empty_text: *const c_char,
) -> usize {
    ensure_gtk_initialized();
    if container.is_null() {
        return 0;
    }

    let widget: gtk::Widget = from_glib_none(container);
    let container = match widget.downcast::<gtk::Box>() {
        Ok(value) => value,
        Err(_) => return 0,
    };

    if state_kind != 0 {
        list_state_widget(&container, state_kind, &cstr(empty_text));
        return 0;
    }

    // Content state owns the entire dedicated list box. Remove loading/empty
    // presentation and index retained native rows by their stable key.
    let mut existing: HashMap<String, gtk::Box> = HashMap::new();
    for child in container.children() {
        let name = child.widget_name().to_string();
        if let Some(key) = name.strip_prefix("linuxtoys-list-row-") {
            if let Ok(row) = child.clone().downcast::<gtk::Box>() {
                existing.insert(key.to_owned(), row);
                continue;
            }
        }
        container.remove(&child);
        child.destroy();
    }

    if count == 0 {
        for (_key, row) in existing {
            container.remove(&row);
            row.destroy();
        }
        return 0;
    }
    if specs.is_null() {
        return 0;
    }

    let specs = std::slice::from_raw_parts(specs, count);
    for (position, spec) in specs.iter().enumerate() {
        let key = cstr(spec.key);
        let row = if let Some(row) = existing.remove(&key) {
            if !update_list_row_from_spec(&row, spec) {
                container.remove(&row);
                row.destroy();
                let replacement = create_list_row_from_spec(spec);
                container.pack_start(&replacement, false, false, 0);
                replacement
            } else {
                row
            }
        } else {
            let row = create_list_row_from_spec(spec);
            container.pack_start(&row, false, false, 0);
            row
        };
        container.reorder_child(&row, position as i32);
    }

    for (_key, row) in existing {
        container.remove(&row);
        row.destroy();
    }

    count
}

fn text_tag(
    buffer: &gtk::TextBuffer,
    name: &str,
    props: &[(&str, &dyn glib::ToValue)],
) -> gtk::TextTag {
    let tag = gtk::TextTag::new(Some(name));

    for (property, value) in props {
        tag.set_property_from_value(property, &value.to_value());
    }

    if let Some(table) = buffer.tag_table() {
        table.add(&tag);
    }

    tag
}

fn insert_tagged(buffer: &gtk::TextBuffer, text: &str, tags: &[&gtk::TextTag]) {
    if text.is_empty() {
        return;
    }

    let mut start = buffer.end_iter();
    let start_offset = start.offset();

    buffer.insert(&mut start, text);

    if tags.is_empty() {
        return;
    }

    let range_start = buffer.iter_at_offset(start_offset);
    let range_end = buffer.end_iter();

    for &tag in tags {
        buffer.apply_tag(tag, &range_start, &range_end);
    }
}

fn hex_bytes(value: &str) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(value.len() * 2);
    for byte in value.as_bytes() {
        out.push(HEX[(byte >> 4) as usize] as char);
        out.push(HEX[(byte & 0x0f) as usize] as char);
    }
    out
}

struct MdTags {
    bold: gtk::TextTag,
    italic: gtk::TextTag,
    code: gtk::TextTag,
    code_block: gtk::TextTag,
    table_header: gtk::TextTag,
    table: gtk::TextTag,
    strike: gtk::TextTag,
    heading: gtk::TextTag,
    base: gtk::TextTag,
    lead: gtk::TextTag,
    quote: gtk::TextTag,
    list: gtk::TextTag,
    rule: gtk::TextTag,
}

fn markdown_tags(buffer: &gtk::TextBuffer) -> MdTags {
    use gtk::pango::Style;
    MdTags {
        bold: text_tag(buffer, "md-bold", &[("weight", &700i32)]),
        italic: text_tag(buffer, "md-italic", &[("style", &Style::Italic)]),
        code: text_tag(buffer, "md-code", &[("family", &"monospace")]),
        code_block: text_tag(
            buffer,
            "md-code-block",
            &[
                ("family", &"monospace"),
                ("left-margin", &14i32),
                ("right-margin", &14i32),
                ("pixels-above-lines", &3i32),
                ("pixels-below-lines", &3i32),
            ],
        ),
        table_header: text_tag(
            buffer,
            "md-table-header",
            &[("family", &"monospace"), ("weight", &700i32)],
        ),
        table: text_tag(buffer, "md-table", &[("family", &"monospace")]),
        strike: text_tag(buffer, "md-strike", &[("strikethrough", &true)]),
        heading: text_tag(
            buffer,
            "md-heading",
            &[("weight", &700i32), ("scale", &1.08f64)],
        ),
        base: text_tag(buffer, "md-base", &[("scale", &1.10f64)]),
        lead: text_tag(buffer, "md-lead", &[("scale", &1.20f64)]),
        quote: text_tag(
            buffer,
            "md-quote",
            &[
                ("style", &Style::Italic),
                ("left-margin", &18i32),
                ("right-margin", &8i32),
            ],
        ),
        list: text_tag(
            buffer,
            "md-list",
            &[
                ("left-margin", &18i32),
                ("indent", &-12i32),
                ("scale", &1.10f64),
            ],
        ),
        rule: text_tag(buffer, "md-rule", &[]),
    }
}

fn find_inline_token(value: &str) -> Option<(usize, usize, &'static str, String, Option<String>)> {
    // Earliest token wins; equal starts preserve the Python regex's precedence.
    let mut best: Option<(usize, usize, usize, &'static str, String, Option<String>)> = None;
    let mut consider = |start: usize,
                        end: usize,
                        pri: usize,
                        kind: &'static str,
                        body: String,
                        extra: Option<String>| {
        if best.as_ref().map_or(true, |b| (start, pri) < (b.0, b.2)) {
            best = Some((start, end, pri, kind, body, extra));
        }
    };
    if let Some(s) = value.find('`') {
        if let Some(e) = value[s + 1..].find('`') {
            consider(
                s,
                s + 1 + e + 1,
                0,
                "code",
                value[s + 1..s + 1 + e].to_string(),
                None,
            );
        }
    }
    if let Some(s) = value.find('[') {
        if let Some(mid) = value[s + 1..].find("](") {
            let m = s + 1 + mid;
            if let Some(e) = value[m + 2..].find(')') {
                let inside = &value[m + 2..m + 2 + e];
                let url = inside.split_whitespace().next().unwrap_or("");
                if !url.is_empty() {
                    consider(
                        s,
                        m + 2 + e + 1,
                        1,
                        "link",
                        value[s + 1..m].to_string(),
                        Some(url.to_string()),
                    );
                }
            }
        }
    }
    for (pat, pri, kind) in [("**", 2, "bold"), ("__", 3, "bold"), ("~~", 4, "strike")] {
        if let Some(s) = value.find(pat) {
            if let Some(e) = value[s + 2..].find(pat) {
                consider(
                    s,
                    s + 2 + e + 2,
                    pri,
                    kind,
                    value[s + 2..s + 2 + e].to_string(),
                    None,
                );
            }
        }
    }
    if let Some(s) = value.find('*') {
        if let Some(e) = value[s + 1..].find('*') {
            consider(
                s,
                s + 1 + e + 1,
                5,
                "italic",
                value[s + 1..s + 1 + e].to_string(),
                None,
            );
        }
    }
    // Underscore emphasis is deliberately conservative like Python's (?<!\\w)...(?!\\w).
    for (s, _) in value.match_indices('_') {
        if s > 0
            && value[..s]
                .chars()
                .next_back()
                .map_or(false, |c| c.is_alphanumeric() || c == '_')
        {
            continue;
        }
        if let Some(rel) = value[s + 1..].find('_') {
            let e = s + 1 + rel;
            if value[e + 1..]
                .chars()
                .next()
                .map_or(false, |c| c.is_alphanumeric() || c == '_')
            {
                continue;
            }
            consider(s, e + 1, 6, "italic", value[s + 1..e].to_string(), None);
            break;
        }
    }
    best.map(|(a, b, _, k, v, e)| (a, b, k, v, e))
}

fn insert_inline(buffer: &gtk::TextBuffer, value: &str, base: &[&gtk::TextTag], tags: &MdTags) {
    let Some((start, end, kind, body, extra)) = find_inline_token(value) else {
        insert_tagged(buffer, value, base);
        return;
    };
    insert_tagged(buffer, &value[..start], base);
    let mut nested: Vec<&gtk::TextTag> = base.to_vec();
    match kind {
        "code" => {
            nested.push(&tags.code);
            insert_tagged(buffer, &body, &nested);
        }
        "bold" => {
            nested.push(&tags.bold);
            insert_inline(buffer, &body, &nested, tags);
        }
        "strike" => {
            nested.push(&tags.strike);
            insert_inline(buffer, &body, &nested, tags);
        }
        "italic" => {
            nested.push(&tags.italic);
            insert_inline(buffer, &body, &nested, tags);
        }
        "link" => {
            use gtk::pango::Underline;
            let url = extra.unwrap_or_default();
            let link = text_tag(
                buffer,
                &format!("md-link-{}", hex_bytes(&url)),
                &[("underline", &Underline::Single)],
            );
            nested.push(&link);
            insert_inline(buffer, &body, &nested, tags);
        }
        _ => insert_tagged(buffer, &body, &nested),
    }
    insert_inline(buffer, &value[end..], base, tags);
}

fn split_table_row(mut value: &str) -> Vec<String> {
    value = value.trim();
    if value.starts_with('|') {
        value = &value[1..];
    }
    if value.ends_with('|') && !value.ends_with("\\|") {
        value = &value[..value.len() - 1];
    }
    let mut cells = Vec::new();
    let mut current = String::new();
    let mut escaped = false;
    for ch in value.chars() {
        if escaped {
            current.push(ch);
            escaped = false;
        } else if ch == '\\' {
            escaped = true;
            current.push(ch);
        } else if ch == '|' {
            cells.push(current.trim().to_string());
            current.clear();
        } else {
            current.push(ch);
        }
    }
    cells.push(current.trim().to_string());
    cells
}

fn table_separator(value: &str) -> Option<Vec<u8>> {
    let cells = split_table_row(value);
    if cells.is_empty() {
        return None;
    }
    let mut out = Vec::new();
    for cell in cells {
        let c: String = cell.chars().filter(|x| !x.is_whitespace()).collect();
        let core = c.trim_matches(':');
        if core.len() < 3 || !core.chars().all(|x| x == '-') {
            return None;
        }
        out.push(if c.starts_with(':') && c.ends_with(':') {
            1
        } else if c.ends_with(':') {
            2
        } else {
            0
        });
    }
    Some(out)
}
fn plain_table_cell(s: &str) -> String {
    s.chars()
        .filter(|c| !matches!(c, '`' | '*' | '_' | '~'))
        .collect()
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_populate_markdown_buffer(
    buffer: *mut gtk::ffi::GtkTextBuffer,
    text: *const c_char,
) -> bool {
    ensure_gtk_initialized();
    if buffer.is_null() {
        return false;
    }
    let buffer: gtk::TextBuffer = from_glib_none(buffer);
    buffer.set_text("");
    let source = cstr(text);
    let tags = markdown_tags(&buffer);
    let lines: Vec<&str> = source.lines().collect();
    let mut i = 0usize;
    let mut in_fence = false;
    let mut fence_char = '`';
    let mut fence_len = 0usize;
    let mut code_lines: Vec<String> = Vec::new();
    let mut lead_started = false;
    let mut lead_finished = false;
    while i < lines.len() {
        let raw = lines[i];
        let line = raw.trim_end();
        let trimmed = line.trim_start();
        let fence_run = trimmed
            .chars()
            .take_while(|c| *c == '`' || *c == '~')
            .collect::<String>();
        if in_fence {
            let closing = !fence_run.is_empty()
                && fence_run.chars().all(|c| c == fence_char)
                && fence_run.len() >= fence_len
                && trimmed[fence_run.len()..].trim().is_empty();
            if closing {
                insert_tagged(&buffer, &code_lines.join("\n"), &[&tags.code_block]);
                code_lines.clear();
                in_fence = false;
                if i + 1 < lines.len() {
                    insert_tagged(&buffer, "\n", &[]);
                }
            } else {
                code_lines.push(raw.to_string());
            }
            i += 1;
            continue;
        }
        if fence_run.len() >= 3
            && fence_run
                .chars()
                .all(|c| c == fence_run.chars().next().unwrap())
            && line.len() - trimmed.len() <= 3
        {
            in_fence = true;
            fence_char = fence_run.chars().next().unwrap();
            fence_len = fence_run.len();
            i += 1;
            continue;
        }
        if line.contains('|') && i + 1 < lines.len() {
            if let Some(aligns) = table_separator(lines[i + 1]) {
                let mut rows = vec![split_table_row(line)];
                i += 2;
                while i < lines.len() && lines[i].contains('|') && !lines[i].trim().is_empty() {
                    rows.push(split_table_row(lines[i]));
                    i += 1;
                }
                let cols = rows.iter().map(|r| r.len()).max().unwrap_or(0);
                for r in &mut rows {
                    r.resize(cols, String::new());
                }
                let widths: Vec<usize> = (0..cols)
                    .map(|c| {
                        rows.iter()
                            .map(|r| plain_table_cell(&r[c]).chars().count())
                            .max()
                            .unwrap_or(0)
                            .min(40)
                    })
                    .collect();
                for (ri, row) in rows.iter().enumerate() {
                    let mut pieces = Vec::new();
                    for c in 0..cols {
                        let mut p = plain_table_cell(&row[c]);
                        let w = widths[c];
                        if p.chars().count() > w {
                            p = p
                                .chars()
                                .take(w.saturating_sub(1).max(1))
                                .collect::<String>()
                                + "…";
                        }
                        let n = p.chars().count();
                        let pad = w.saturating_sub(n);
                        p = match aligns.get(c).copied().unwrap_or(0) {
                            2 => format!("{}{}", " ".repeat(pad), p),
                            1 => {
                                let l = pad / 2;
                                format!("{}{}{}", " ".repeat(l), p, " ".repeat(pad - l))
                            }
                            _ => format!("{}{}", p, " ".repeat(pad)),
                        };
                        pieces.push(p);
                    }
                    insert_tagged(
                        &buffer,
                        &pieces.join(" | "),
                        &[if ri == 0 {
                            &tags.table_header
                        } else {
                            &tags.table
                        }],
                    );
                    if ri == 0 {
                        insert_tagged(&buffer, "\n", &[&tags.table]);
                        let seps: Vec<String> = widths
                            .iter()
                            .enumerate()
                            .map(|(c, w)| match aligns.get(c).copied().unwrap_or(0) {
                                1 if *w >= 2 => format!(":{}:", "-".repeat(w - 2)),
                                2 if *w >= 1 => format!("{}:", "-".repeat(w - 1)),
                                _ => "-".repeat(*w),
                            })
                            .collect();
                        insert_tagged(&buffer, &seps.join("-+-"), &[&tags.table]);
                    }
                    if ri + 1 < rows.len() {
                        insert_tagged(&buffer, "\n", &[]);
                    }
                }
                if i < lines.len() {
                    insert_tagged(&buffer, "\n", &[]);
                }
                continue;
            }
        }
        let t = line.trim_start();
        let heading_hash = t.chars().take_while(|c| *c == '#').count();
        let heading =
            heading_hash >= 1 && heading_hash <= 6 && t.chars().nth(heading_hash) == Some(' ');
        let quote = t.starts_with('>');
        let unordered = {
            let x = t.as_bytes();
            x.len() > 2 && (x[0] == b'-' || x[0] == b'+' || x[0] == b'*') && x[1] == b' '
        };
        let ordered_end = t.find(|c: char| c == '.' || c == ')').filter(|&p| {
            p > 0 && t[..p].chars().all(|c| c.is_ascii_digit()) && t[p + 1..].starts_with(' ')
        });
        let compact: String = t.chars().filter(|c| !c.is_whitespace()).collect();
        let rule = compact.len() >= 3
            && compact
                .chars()
                .next()
                .map_or(false, |c| matches!(c, '-' | '*' | '_'))
            && compact
                .chars()
                .all(|c| c == compact.chars().next().unwrap());
        let is_block = heading || quote || unordered || ordered_end.is_some() || rule;
        if lead_started && !lead_finished && (t.is_empty() || is_block) {
            lead_finished = true;
        }
        if rule {
            insert_tagged(&buffer, "────────────────────────", &[&tags.rule]);
        } else if heading {
            let body = t[heading_hash..].trim().trim_end_matches('#').trim_end();
            insert_inline(&buffer, body, &[&tags.heading], &tags);
        } else if unordered {
            let indent = line.len() - t.len();
            let depth = (indent / 2).min(4);
            insert_tagged(
                &buffer,
                &format!("{}• ", "    ".repeat(depth)),
                &[&tags.list],
            );
            insert_inline(&buffer, &t[2..], &[&tags.list], &tags);
        } else if let Some(p) = ordered_end {
            let indent = line.len() - t.len();
            let depth = (indent / 2).min(4);
            insert_tagged(
                &buffer,
                &format!("{}{}. ", "    ".repeat(depth), &t[..p]),
                &[&tags.list],
            );
            insert_inline(&buffer, t[p + 2..].trim_start(), &[&tags.list], &tags);
        } else if quote {
            insert_inline(
                &buffer,
                t[1..].strip_prefix(' ').unwrap_or(&t[1..]),
                &[&tags.quote],
                &tags,
            );
        } else if !t.is_empty() {
            if !lead_started {
                lead_started = true;
            }
            insert_inline(
                &buffer,
                line,
                &[if !lead_finished {
                    &tags.lead
                } else {
                    &tags.base
                }],
                &tags,
            );
        }
        if i + 1 < lines.len() {
            insert_tagged(&buffer, "\n", &[]);
        }
        i += 1;
    }
    if in_fence {
        insert_tagged(&buffer, &code_lines.join("\n"), &[&tags.code_block]);
    }
    true
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_populate_appstream_buffer(
    buffer: *mut gtk::ffi::GtkTextBuffer,
    json: *const c_char,
) -> bool {
    ensure_gtk_initialized();
    if buffer.is_null() {
        return false;
    }
    let buffer: gtk::TextBuffer = from_glib_none(buffer);
    buffer.set_text("");
    let value: serde_json::Value = match serde_json::from_str(&cstr(json)) {
        Ok(v) => v,
        Err(_) => return false,
    };
    use gtk::pango::Style;
    let base = text_tag(&buffer, "as-base", &[("scale", &1.10f64)]);
    let lead = text_tag(&buffer, "as-lead", &[("scale", &1.20f64)]);
    let list = text_tag(
        &buffer,
        "as-list",
        &[
            ("left-margin", &18i32),
            ("indent", &-12i32),
            ("scale", &1.10f64),
        ],
    );
    let bold = text_tag(&buffer, "as-bold", &[("weight", &700i32)]);
    let italic = text_tag(&buffer, "as-italic", &[("style", &Style::Italic)]);
    let code = text_tag(&buffer, "as-code", &[("family", &"monospace")]);
    let mut first = true;
    let mut rendered = 0usize;
    let insert_spans =
        |buffer: &gtk::TextBuffer, spans: &serde_json::Value, base_tags: Vec<&gtk::TextTag>| {
            if let Some(items) = spans.as_array() {
                for span in items {
                    let text = span.get("text").and_then(|v| v.as_str()).unwrap_or("");
                    if text.is_empty() {
                        continue;
                    }
                    let mut ts = base_tags.clone();
                    if let Some(styles) = span.get("styles").and_then(|v| v.as_array()) {
                        for st in styles.iter().filter_map(|v| v.as_str()) {
                            match st {
                                "bold" => ts.push(&bold),
                                "italic" => ts.push(&italic),
                                "code" => ts.push(&code),
                                _ => {}
                            }
                        }
                    }
                    insert_tagged(buffer, text, &ts);
                }
            }
        };
    if let Some(blocks) = value.as_array() {
        for block in blocks {
            let ty = block.get("type").and_then(|v| v.as_str()).unwrap_or("");
            match ty {
                "paragraph" => {
                    if rendered > 0 {
                        insert_tagged(&buffer, "\n\n", &[]);
                    }
                    insert_spans(
                        &buffer,
                        block.get("spans").unwrap_or(&serde_json::Value::Null),
                        vec![if first { &lead } else { &base }],
                    );
                    first = false;
                    rendered += 1;
                }
                "unordered_list" | "ordered_list" => {
                    if rendered > 0 {
                        insert_tagged(&buffer, "\n\n", &[]);
                    }
                    if let Some(items) = block.get("items").and_then(|v| v.as_array()) {
                        for (idx, item) in items.iter().enumerate() {
                            if idx > 0 {
                                insert_tagged(&buffer, "\n", &[]);
                            }
                            let prefix = if ty == "ordered_list" {
                                format!("{}. ", idx + 1)
                            } else {
                                "• ".to_string()
                            };
                            insert_tagged(&buffer, &prefix, &[&list]);
                            insert_spans(&buffer, item, vec![&list]);
                        }
                    }
                    rendered += 1;
                }
                _ => {}
            }
        }
    }
    true
}

#[repr(C)]
pub struct LtGuiDeveloperLineSpec {
    developer: *const c_char,
    badge_path: *const c_char,
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_add_app_page_developer_line(
    infos_box: *mut gtk::ffi::GtkWidget,
    spec: *const LtGuiDeveloperLineSpec,
) -> bool {
    ensure_gtk_initialized();
    if infos_box.is_null() || spec.is_null() {
        return false;
    }
    let widget: gtk::Widget = from_glib_none(infos_box);
    let infos = match widget.downcast::<gtk::Box>() {
        Ok(v) => v,
        Err(_) => return false,
    };
    let spec = &*spec;
    let developer = cstr(spec.developer);
    if developer.is_empty() {
        return true;
    }

    let row = gtk::Box::new(gtk::Orientation::Horizontal, 6);
    row.set_widget_name("linuxtoys-app-developer-row");
    row.set_halign(gtk::Align::Start);
    row.set_margin_bottom(5);
    let label = gtk::Label::new(None);
    label.set_widget_name("linuxtoys-app-developer-label");
    label.set_markup(&format!(
        "<span size=\"small\" weight=\"bold\">{}</span>",
        glib::markup_escape_text(&developer)
    ));
    label.set_halign(gtk::Align::Start);
    label.set_selectable(false);
    label.set_can_focus(false);
    row.pack_start(&label, false, false, 0);

    let badge_path = cstr(spec.badge_path);
    if !badge_path.is_empty() {
        if let Some(pixbuf) = load_scaled(&badge_path, 16, 16) {
            let badge = gtk::Image::from_pixbuf(Some(&pixbuf));
            badge.set_widget_name("linuxtoys-app-developer-badge");
            row.pack_start(&badge, false, false, 0);
        }
    }
    infos.pack_start(&row, false, false, 0);
    infos.reorder_child(&row, 1);
    row.show_all();
    true
}

#[repr(C)]
pub struct LtGuiPrivacyRowSpec {
    icon_name: *const c_char,
    title: *const c_char,
    detail: *const c_char,
    level: u8,
    full_width: u8,
}

#[repr(C)]
pub struct LtGuiPrivacyNoticeSpec {
    title: *const c_char,
    source: *const c_char,
    rows: *const LtGuiPrivacyRowSpec,
    row_count: usize,
    expand_label: *const c_char,
    collapse_label: *const c_char,
}

const PRIVACY_TILE_MIN_WIDTH: i32 = 200;

fn privacy_grid_columns(
    available_width: i32,
    row_count: usize,
    column_spacing: i32,
    natural_tile_width: i32,
) -> u32 {
    let max_columns = row_count.min(6);
    if available_width <= 1 {
        return max_columns.max(1) as u32;
    }
    let tile_width = natural_tile_width.max(PRIVACY_TILE_MIN_WIDTH);
    let fitted = (available_width + column_spacing) / (tile_width + column_spacing);
    let fit = fitted.clamp(1, 6).min(max_columns as i32);
    let mut best_columns = 1usize;
    let mut best_last_row = 0usize;
    for columns in 1..=fit as usize {
        let last_row = if row_count % columns == 0 {
            columns
        } else {
            row_count % columns
        };
        if last_row > best_last_row || (last_row == best_last_row && columns > best_columns) {
            best_last_row = last_row;
            best_columns = columns;
        }
    }
    best_columns as u32
}

unsafe fn create_privacy_row(row_spec: &LtGuiPrivacyRowSpec) -> gtk::Box {
    let row = gtk::Box::new(gtk::Orientation::Horizontal, 10);
    row.set_widget_name("linuxtoys-app-privacy-row");
    row.set_size_request(PRIVACY_TILE_MIN_WIDTH, -1);
    let row_style = row.style_context();
    row_style.add_class("linuxtoys-app-privacy-row");
    if row_spec.level == 1 {
        row_style.add_class("linuxtoys-app-privacy-row-caution");
    } else if row_spec.level >= 2 {
        row_style.add_class("linuxtoys-app-privacy-row-warning");
    }
    row.set_hexpand(true);
    row.set_valign(gtk::Align::Fill);

    let mut icon_name = cstr(row_spec.icon_name);
    if icon_name.is_empty() {
        icon_name.push_str("dialog-information-symbolic");
    }
    let row_icon = gtk::Image::from_icon_name(
        Some(&resolve_symbolic_icon(&icon_name)),
        gtk::IconSize::Button,
    );
    row_icon.set_valign(gtk::Align::Start);
    row_icon.set_margin_top(3);
    row.pack_start(&row_icon, false, false, 0);

    let text = gtk::Box::new(gtk::Orientation::Vertical, 1);
    text.set_hexpand(true);

    let row_title = gtk::Label::new(None);
    row_title.set_markup(&format!(
        "<span weight=\"bold\">{}</span>",
        glib::markup_escape_text(&cstr(row_spec.title))
    ));
    row_title.set_xalign(0.0);
    row_title.set_halign(gtk::Align::Fill);
    row_title.set_hexpand(true);
    row_title.set_line_wrap(true);
    row_title.set_line_wrap_mode(gtk::pango::WrapMode::WordChar);
    row_title.set_max_width_chars(16);
    row_title.set_widget_name("linuxtoys-app-privacy-row-title");
    row_title
        .style_context()
        .add_class("linuxtoys-app-privacy-row-title");
    text.pack_start(&row_title, false, false, 0);

    let directory_entries = if row_spec.full_width != 0 {
        Some(
            cstr(row_spec.detail)
                .lines()
                .map(str::trim)
                .filter(|line| !line.is_empty())
                .map(str::to_string)
                .collect::<Vec<_>>(),
        )
        .filter(|entries| !entries.is_empty())
    } else {
        None
    };

    if let Some(entries) = directory_entries {
        let entries_box = gtk::Box::new(gtk::Orientation::Vertical, 2);
        entries_box.set_widget_name("linuxtoys-app-privacy-directory-entries");
        entries_box
            .style_context()
            .add_class("linuxtoys-app-privacy-directory-entries");
        entries_box.set_valign(gtk::Align::Start);
        entries_box.set_hexpand(true);
        entries_box.set_margin_top(4);

        for entry in &entries {
            let entry_label = gtk::Label::new(None);
            entry_label.set_markup(&format!(
                "<span size=\"small\">• {}</span>",
                glib::markup_escape_text(entry)
            ));
            entry_label.set_xalign(0.0);
            entry_label.set_halign(gtk::Align::Fill);
            entry_label.set_hexpand(true);
            entry_label.set_line_wrap(true);
            entry_label.set_line_wrap_mode(gtk::pango::WrapMode::WordChar);
            entry_label.set_max_width_chars(28);
            entry_label
                .style_context()
                .add_class("linuxtoys-app-privacy-row-detail");
            entries_box.pack_start(&entry_label, false, false, 0);
        }
        text.pack_start(&entries_box, false, false, 0);
    } else {
        let detail = gtk::Label::new(None);
        detail.set_markup(&format!(
            "<span size=\"small\">{}</span>",
            glib::markup_escape_text(&cstr(row_spec.detail))
        ));
        detail.set_xalign(0.0);
        detail.set_halign(gtk::Align::Fill);
        detail.set_hexpand(true);
        detail.set_line_wrap(true);
        detail.set_line_wrap_mode(gtk::pango::WrapMode::WordChar);
        detail.set_max_width_chars(16);
        detail.set_widget_name("linuxtoys-app-privacy-row-detail");
        detail
            .style_context()
            .add_class("linuxtoys-app-privacy-row-detail");
        text.pack_start(&detail, false, false, 0);
    }

    row.pack_start(&text, true, true, 0);
    row
}

struct PrivacyGridState {
    container: gtk::Layout,
    rows: Vec<gtk::Box>,
    natural_width: i32,
    last_width: Option<i32>,
    layout_scheduled: bool,
}

fn privacy_grid_natural_width(rows: &[gtk::Box], directory_group: bool) -> i32 {
    if directory_group {
        PRIVACY_TILE_MIN_WIDTH
    } else {
        rows.iter()
            .map(|row| row.preferred_width().1)
            .max()
            .unwrap_or(260)
    }
}

fn layout_privacy_grid(state: &Rc<RefCell<PrivacyGridState>>, width: i32) {
    let mut state = state.borrow_mut();
    let columns =
        privacy_grid_columns(width, state.rows.len(), 12, state.natural_width).max(1) as usize;
    let mut y = 0;
    for chunk in state.rows.chunks(columns) {
        let count = chunk.len() as i32;
        let usable_width = (width - 12 * (count - 1)).max(count);
        let base_width = usable_width / count;
        let extra_pixels = usable_width % count;
        let row_widths: Vec<i32> = (0..count)
            .map(|index| base_width + i32::from(index < extra_pixels))
            .collect();
        let row_height = chunk
            .iter()
            .zip(&row_widths)
            .map(|(row, row_width)| row.preferred_height_for_width(*row_width).1)
            .max()
            .unwrap_or(1)
            .max(1);

        let mut x = 0;
        for (row, row_width) in chunk.iter().zip(row_widths) {
            row.set_size_request(row_width, row_height);
            state.container.move_(row, x, y);
            x += row_width + 12;
        }
        y += row_height + 12;
    }
    state.container.set_size_request(-1, (y - 12).max(0));
    state.last_width = Some(width);
}

unsafe fn create_privacy_grid(
    rows: &[&LtGuiPrivacyRowSpec],
    directory_group: bool,
) -> gtk::Layout {
    let container = gtk::Layout::new(None::<&gtk::Adjustment>, None::<&gtk::Adjustment>);
    container.set_widget_name("linuxtoys-app-privacy-grid");
    container
        .style_context()
        .add_class("linuxtoys-app-privacy-grid");
    if directory_group {
        container
            .style_context()
            .add_class("linuxtoys-app-privacy-directory-grid");
    }
    container.set_valign(gtk::Align::Start);
    container.set_hexpand(true);
    container.set_margin_top(4);

    let mut row_widgets = Vec::with_capacity(rows.len());
    for row_spec in rows {
        let row = create_privacy_row(row_spec);
        if directory_group {
            row.set_widget_name("linuxtoys-app-privacy-directory");
            row.style_context()
                .add_class("linuxtoys-app-privacy-directory");
        }
        container.put(&row, 0, 0);
        row_widgets.push(row);
    }

    let natural_width = privacy_grid_natural_width(&row_widgets, directory_group);
    let state = Rc::new(RefCell::new(PrivacyGridState {
        container: container.clone(),
        rows: row_widgets,
        natural_width,
        last_width: None,
        layout_scheduled: false,
    }));
    let initial_columns = std::cmp::min(rows.len().max(1), 6) as i32;
    let initial_width = initial_columns * (natural_width + 12) - 12;
    layout_privacy_grid(&state, initial_width);

    let allocation_state = state.clone();
    container.connect_size_allocate(move |_grid, allocation| {
        let should_schedule = {
            let mut state = allocation_state.borrow_mut();
            let width_changed = state.last_width != Some(allocation.width());
            if width_changed && !state.layout_scheduled {
                state.layout_scheduled = true;
                true
            } else {
                false
            }
        };
        if !should_schedule {
            return;
        }
        let state = allocation_state.clone();
        glib::idle_add_local_once(move || {
            state.borrow_mut().layout_scheduled = false;
            let width = state.borrow().container.allocated_width();
            layout_privacy_grid(&state, width);
            state.borrow().container.queue_resize();
        });
    });

    container
}

unsafe fn append_privacy_row_grids(
    container: &gtk::Box,
    rows: &[&LtGuiPrivacyRowSpec],
) {
    let grid_rows: Vec<&LtGuiPrivacyRowSpec> = rows
        .iter()
        .copied()
        .filter(|row_spec| row_spec.full_width == 0)
        .collect();
    if !grid_rows.is_empty() {
        let grid = create_privacy_grid(&grid_rows, false);
        container.pack_start(&grid, false, false, 0);
    }
    let directory_rows: Vec<&LtGuiPrivacyRowSpec> = rows
        .iter()
        .copied()
        .filter(|row_spec| row_spec.full_width != 0)
        .collect();
    if !directory_rows.is_empty() {
        let grid = create_privacy_grid(&directory_rows, true);
        container.pack_start(&grid, false, false, 0);
    }
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_populate_app_page_privacy_notice(
    holder: *mut gtk::ffi::GtkWidget,
    spec: *const LtGuiPrivacyNoticeSpec,
) -> bool {
    ensure_gtk_initialized();
    if holder.is_null() || spec.is_null() {
        return false;
    }

    let holder_widget: gtk::Widget = from_glib_none(holder);
    let holder = match holder_widget.downcast::<gtk::Box>() {
        Ok(v) => v,
        Err(_) => return false,
    };
    let spec = &*spec;
    if spec.row_count > 64 || (spec.row_count > 0 && spec.rows.is_null()) {
        return false;
    }

    let card = gtk::Box::new(gtk::Orientation::Vertical, 8);
    card.set_widget_name("linuxtoys-app-privacy-notice");
    card.style_context()
        .add_class("linuxtoys-app-privacy-notice");

    let header = gtk::Box::new(gtk::Orientation::Vertical, 3);
    header.set_widget_name("linuxtoys-app-privacy-header");
    header
        .style_context()
        .add_class("linuxtoys-app-privacy-header");
    header.set_halign(gtk::Align::Center);
    header.set_hexpand(true);

    let title_row = gtk::Box::new(gtk::Orientation::Horizontal, 8);
    title_row.set_halign(gtk::Align::Center);

    let header_icon = gtk::Image::from_icon_name(
        Some(&resolve_symbolic_icon("security-high-symbolic")),
        gtk::IconSize::Button,
    );
    header_icon.set_widget_name("linuxtoys-app-privacy-icon");
    header_icon.set_valign(gtk::Align::Center);
    title_row.pack_start(&header_icon, false, false, 0);

    let title = gtk::Label::new(None);
    title.set_markup(&format!(
        "<span weight=\"bold\" size=\"large\">{}</span>",
        glib::markup_escape_text(&cstr(spec.title))
    ));
    title.set_xalign(0.5);
    title.set_halign(gtk::Align::Center);
    title.set_justify(gtk::Justification::Center);
    title.set_line_wrap(true);
    title.set_line_wrap_mode(gtk::pango::WrapMode::WordChar);
    title.set_max_width_chars(64);
    title.set_widget_name("linuxtoys-app-privacy-title");
    title
        .style_context()
        .add_class("linuxtoys-app-privacy-title");
    title_row.pack_start(&title, false, false, 0);
    header.pack_start(&title_row, false, false, 0);

    let source = gtk::Label::new(None);
    source.set_markup(&format!(
        "<span size=\"small\">{}</span>",
        glib::markup_escape_text(&cstr(spec.source))
    ));
    source.set_xalign(0.5);
    source.set_halign(gtk::Align::Center);
    source.set_justify(gtk::Justification::Center);
    source.set_line_wrap(true);
    source.set_line_wrap_mode(gtk::pango::WrapMode::WordChar);
    source.set_hexpand(true);
    source.set_widget_name("linuxtoys-app-privacy-source");
    source
        .style_context()
        .add_class("linuxtoys-app-privacy-source");
    source.style_context().add_class("dim-label");
    header.pack_start(&source, false, false, 0);
    card.pack_start(&header, false, false, 0);

    let rows = if spec.row_count > 0 {
        std::slice::from_raw_parts(spec.rows, spec.row_count)
    } else {
        &[]
    };
    let highest_level = rows
        .iter()
        .map(|row| row.level.min(2))
        .max()
        .unwrap_or(0);
    let summary_rows: Vec<&LtGuiPrivacyRowSpec> = if highest_level >= 1 {
        rows.iter()
            .filter(|row| row.level.min(2) == highest_level)
            .collect()
    } else {
        Vec::new()
    };
    let all_rows: Vec<&LtGuiPrivacyRowSpec> = rows.iter().collect();

    if !rows.is_empty() {
        if summary_rows.len() == rows.len() {
            append_privacy_row_grids(&card, &all_rows);
        } else {
            let expand_text = {
                let value = cstr(spec.expand_label);
                if value.is_empty() {
                    "Expand".to_string()
                } else {
                    value
                }
            };
            let collapse_text = {
                let value = cstr(spec.collapse_label);
                if value.is_empty() {
                    "Collapse".to_string()
                } else {
                    value
                }
            };

            let toggle = gtk::Button::new();
            toggle.set_widget_name("linuxtoys-app-privacy-toggle");
            toggle.set_relief(gtk::ReliefStyle::None);
            toggle.set_halign(gtk::Align::Center);
            toggle
                .style_context()
                .add_class("linuxtoys-app-privacy-toggle");

            let toggle_content = gtk::Box::new(gtk::Orientation::Horizontal, 6);
            toggle_content.set_halign(gtk::Align::Center);
            toggle_content.set_valign(gtk::Align::Center);
            let toggle_icon = gtk::Image::from_icon_name(
                Some(&resolve_symbolic_icon("pan-down-symbolic")),
                gtk::IconSize::Button,
            );
            let toggle_label = gtk::Label::new(Some(&expand_text));
            toggle_content.pack_start(&toggle_icon, false, false, 0);
            toggle_content.pack_start(&toggle_label, false, false, 0);
            toggle.add(&toggle_content);
            toggle.set_tooltip_text(Some(&expand_text));
            card.pack_start(&toggle, false, false, 0);

            let has_summary = !summary_rows.is_empty();
            let collapsed_box = gtk::Box::new(gtk::Orientation::Vertical, 0);
            if has_summary {
                append_privacy_row_grids(&collapsed_box, &summary_rows);
                card.pack_start(&collapsed_box, false, false, 0);
            }
            let expanded_box = gtk::Box::new(gtk::Orientation::Vertical, 0);
            append_privacy_row_grids(&expanded_box, &all_rows);
            expanded_box.set_no_show_all(true);
            card.pack_start(&expanded_box, false, false, 0);

            let expanded = Rc::new(Cell::new(false));
            let pan_up = resolve_symbolic_icon("pan-up-symbolic");
            let pan_down = resolve_symbolic_icon("pan-down-symbolic");
            let toggle_icon_signal = toggle_icon.clone();
            let toggle_label_signal = toggle_label.clone();
            let collapsed_signal = collapsed_box.clone();
            let expanded_signal = expanded_box.clone();
            let expand_signal = expand_text.clone();
            let collapse_signal = collapse_text.clone();
            toggle.connect_clicked(move |button| {
                let now_expanded = !expanded.get();
                expanded.set(now_expanded);
                let (icon_name, label_text) = if now_expanded {
                    (pan_up.as_str(), collapse_signal.as_str())
                } else {
                    (pan_down.as_str(), expand_signal.as_str())
                };
                toggle_icon_signal.set_from_icon_name(Some(icon_name), gtk::IconSize::Button);
                toggle_label_signal.set_label(label_text);
                button.set_tooltip_text(Some(label_text));
                if now_expanded {
                    collapsed_signal.hide();
                    expanded_signal.set_no_show_all(false);
                    expanded_signal.show_all();
                } else {
                    expanded_signal.hide();
                    expanded_signal.set_no_show_all(true);
                    if has_summary {
                        collapsed_signal.show_all();
                    } else {
                        collapsed_signal.hide();
                    }
                }
            });
        }
    }

    for child in holder.children() {
        holder.remove(&child);
        child.destroy();
    }
    holder.pack_start(&card, false, false, 0);
    card.show_all();
    true
}

#[repr(C)]
pub struct LtGuiActionButtonSpec {
    label: *const c_char,
    icon_name: *const c_char,
    dropdown: u8,
    suggested: u8,
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_add_app_page_action_button(
    controls: *mut gtk::ffi::GtkWidget,
    spec: *const LtGuiActionButtonSpec,
) -> bool {
    ensure_gtk_initialized();
    if controls.is_null() || spec.is_null() {
        return false;
    }
    let widget: gtk::Widget = from_glib_none(controls);
    let controls = match widget.downcast::<gtk::Box>() {
        Ok(v) => v,
        Err(_) => return false,
    };
    let spec = &*spec;
    let button: gtk::Widget = if spec.dropdown != 0 {
        gtk::MenuButton::new().upcast()
    } else {
        gtk::Button::new().upcast()
    };
    button.set_widget_name("linuxtoys-app-extra-action");
    if spec.suggested != 0 {
        button.style_context().add_class("suggested-action");
    }
    let content = gtk::Box::new(gtk::Orientation::Horizontal, 6);
    content.set_margin_start(8);
    content.set_margin_end(8);
    let icon = gtk::Image::from_icon_name(Some(&cstr(spec.icon_name)), gtk::IconSize::Button);
    content.pack_start(&icon, false, false, 0);
    let label = gtk::Label::new(Some(cstr(spec.label).trim()));
    content.pack_start(&label, false, false, 0);
    if spec.dropdown != 0 {
        let arrow = gtk::Image::from_icon_name(
            Some(&resolve_symbolic_icon("pan-down-symbolic")),
            gtk::IconSize::Button,
        );
        content.pack_start(&arrow, false, false, 0);
    }
    if let Ok(container) = button.clone().downcast::<gtk::Container>() {
        container.add(&content);
    }
    controls.pack_start(&button, false, false, 0);
    button.show_all();
    true
}

#[repr(C)]
pub struct LtGuiScreenshotChromeSpec {
    previous_tooltip: *const c_char,
    next_tooltip: *const c_char,
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_populate_screenshot_chrome(
    outer: *mut gtk::ffi::GtkWidget,
    stack: *mut gtk::ffi::GtkWidget,
    spec: *const LtGuiScreenshotChromeSpec,
) -> bool {
    ensure_gtk_initialized();
    if outer.is_null() || stack.is_null() || spec.is_null() {
        return false;
    }
    let outer_w: gtk::Widget = from_glib_none(outer);
    let outer = match outer_w.downcast::<gtk::Box>() {
        Ok(v) => v,
        Err(_) => return false,
    };
    let stack_w: gtk::Widget = from_glib_none(stack);
    let spec = &*spec;
    let row = gtk::Box::new(gtk::Orientation::Horizontal, 10);
    row.set_widget_name("linuxtoys-screenshot-row");
    let prev = gtk::Button::from_icon_name(
        Some(&resolve_symbolic_icon("go-previous-symbolic")),
        gtk::IconSize::Button,
    );
    prev.set_widget_name("linuxtoys-screenshot-previous");
    prev.set_tooltip_text(Some(&cstr(spec.previous_tooltip)));
    let next = gtk::Button::from_icon_name(
        Some(&resolve_symbolic_icon("go-next-symbolic")),
        gtk::IconSize::Button,
    );
    next.set_widget_name("linuxtoys-screenshot-next");
    next.set_tooltip_text(Some(&cstr(spec.next_tooltip)));
    row.pack_start(&prev, false, false, 0);
    row.pack_start(&stack_w, true, true, 0);
    row.pack_start(&next, false, false, 0);
    outer.pack_start(&row, false, false, 0);
    let counter = gtk::Label::new(None);
    counter.set_widget_name("linuxtoys-screenshot-counter");
    counter.set_halign(gtk::Align::Center);
    outer.pack_start(&counter, false, false, 0);
    true
}

// ---------------------------------------------------------------------------
// Native screenshot carousel, lightbox and lazy variant selection
// ---------------------------------------------------------------------------

mod width_neutral_widgets {
    use glib::subclass::prelude::*;
    use gtk::subclass::prelude::*;

    #[derive(Default)]
    pub struct WidthNeutralStack;
    #[glib::object_subclass]
    impl ObjectSubclass for WidthNeutralStack {
        const NAME: &'static str = "LtWidthNeutralStack";
        type Type = super::WidthNeutralStack;
        type ParentType = gtk::Stack;
    }
    impl ObjectImpl for WidthNeutralStack {}
    impl WidgetImpl for WidthNeutralStack {
        fn preferred_width(&self) -> (i32, i32) {
            (0, 0)
        }
        fn preferred_width_for_height(&self, _height: i32) -> (i32, i32) {
            (0, 0)
        }
    }
    impl ContainerImpl for WidthNeutralStack {}
    impl StackImpl for WidthNeutralStack {}

    #[derive(Default)]
    pub struct WidthNeutralFrame;
    #[glib::object_subclass]
    impl ObjectSubclass for WidthNeutralFrame {
        const NAME: &'static str = "LtWidthNeutralScreenshotFrame";
        type Type = super::WidthNeutralFrame;
        type ParentType = gtk::Box;
    }
    impl ObjectImpl for WidthNeutralFrame {}
    impl WidgetImpl for WidthNeutralFrame {
        fn preferred_width(&self) -> (i32, i32) {
            (0, 0)
        }
        fn preferred_width_for_height(&self, _height: i32) -> (i32, i32) {
            (0, 0)
        }
    }
    impl ContainerImpl for WidthNeutralFrame {}
    impl BoxImpl for WidthNeutralFrame {}
}

glib::wrapper! {
    pub struct WidthNeutralStack(ObjectSubclass<width_neutral_widgets::WidthNeutralStack>)
        @extends gtk::Stack, gtk::Container, gtk::Widget,
        @implements gtk::Buildable;
}
glib::wrapper! {
    pub struct WidthNeutralFrame(ObjectSubclass<width_neutral_widgets::WidthNeutralFrame>)
        @extends gtk::Box, gtk::Container, gtk::Widget,
        @implements gtk::Buildable;
}

#[derive(Clone)]
struct ScreenshotVariant {
    url: String,
    width: i32,
}

struct ScreenshotSlide {
    frame: glib::WeakRef<WidthNeutralFrame>,
    image: glib::WeakRef<gtk::Image>,
    overlay: glib::WeakRef<gtk::Overlay>,
    spinner: Option<gtk::Spinner>,
    variants: Vec<ScreenshotVariant>,
    requested_url: String,
    decode_token: u64,
    master: Option<Pixbuf>,
    display_size: Option<(i32, i32)>,
    fitting: bool,
    initial_gate_pending: bool,
    initial_gate_settled: bool,
}

struct ScreenshotStackState {
    counter: Option<glib::WeakRef<gtk::Label>>,
    frames: Vec<usize>,
    index: usize,
}

struct LightboxState {
    overlay: gtk::EventBox,
    image: gtk::Image,
    frame_key: Option<usize>,
    pixbuf: Option<Pixbuf>,
    scaled: Option<Pixbuf>,
    scaled_key: Option<(usize, i32, i32)>,
    request_id: u64,
}

struct LightboxPending {
    request_id: u64,
}

thread_local! {
    static SCREENSHOT_SLIDES: RefCell<HashMap<usize, ScreenshotSlide>> =
        RefCell::new(HashMap::new());
    static SCREENSHOT_STACKS: RefCell<HashMap<usize, ScreenshotStackState>> =
        RefCell::new(HashMap::new());
    static SCREENSHOT_FORMATS: RefCell<Option<HashSet<String>>> = RefCell::new(None);
    static LIGHTBOX_STATE: RefCell<Option<LightboxState>> = RefCell::new(None);
    static LIGHTBOX_PENDING: RefCell<HashMap<PathBuf, LightboxPending>> =
        RefCell::new(HashMap::new());
}

fn screenshot_format_supported(url: &str) -> bool {
    if !is_remote_url(url) {
        return true;
    }
    let path = url.split('?').next().unwrap_or(url);
    let suffix = path.rsplit('.').next().unwrap_or("").to_ascii_lowercase();
    let format_name = match suffix.as_str() {
        "jpg" | "jpeg" => "jpeg",
        "png" => "png",
        "webp" => "webp",
        "avif" => "avif",
        "jxl" => "jxl",
        "svg" => "svg",
        _ => return true,
    };
    SCREENSHOT_FORMATS.with(|cache| {
        let mut cache = cache.borrow_mut();
        if cache.is_none() {
            let formats = Pixbuf::formats()
                .iter()
                .filter_map(|format| format.name().map(|name| name.to_ascii_lowercase()))
                .collect();
            *cache = Some(formats);
        }
        cache.as_ref().is_some_and(|names| names.contains(format_name))
    })
}

fn screenshot_variants_from_json(screenshot: &serde_json::Value) -> Vec<ScreenshotVariant> {
    let mut raw: Vec<(String, i32, i32)> = Vec::new();
    let mut seen = HashSet::new();
    let mut push = |url: &str, width: i64, height: i64| {
        let value = url.trim();
        if value.is_empty() || !seen.insert(value.to_string()) {
            return;
        }
        raw.push((
            value.to_string(),
            width.clamp(0, i32::MAX as i64) as i32,
            height.clamp(0, i32::MAX as i64) as i32,
        ));
    };
    let extract_number = |value: Option<&serde_json::Value>| -> i64 {
        match value {
            Some(serde_json::Value::Number(n)) => n.as_i64().unwrap_or(0),
            Some(serde_json::Value::String(s)) => s.trim().parse::<i64>().unwrap_or(0),
            _ => 0,
        }
    };
    if let Some(object) = screenshot.as_object() {
        if let Some(images) = object.get("images").and_then(|v| v.as_array()) {
            for item in images {
                if let Some(obj) = item.as_object() {
                    let url = obj.get("url").and_then(|v| v.as_str()).unwrap_or("");
                    push(
                        url,
                        extract_number(obj.get("width")),
                        extract_number(obj.get("height")),
                    );
                } else if let Some(url) = item.as_str() {
                    push(url, 0, 0);
                }
            }
        }
    } else if let Some(url) = screenshot.as_str() {
        push(url, 0, 0);
    }
    // Stable sort preserves the upstream order for equal dimensions.
    raw.sort_by_key(|item| (item.1, item.2));
    raw.into_iter()
        .map(|(url, width, _height)| ScreenshotVariant { url, width })
        .collect()
}

fn choose_screenshot_variant(variants: &[ScreenshotVariant], target_width: i32) -> Option<ScreenshotVariant> {
    if variants.is_empty() {
        return None;
    }
    let sized: Vec<&ScreenshotVariant> = variants.iter().filter(|v| v.width > 0).collect();
    if sized.is_empty() {
        return Some(variants[0].clone());
    }
    for variant in &sized {
        if variant.width >= target_width {
            return Some((*variant).clone());
        }
    }
    sized.last().map(|variant| (*variant).clone())
}

fn screenshot_target_width(frame: &impl IsA<gtk::Widget>, allocation_width: i32) -> i32 {
    let width = if allocation_width != 0 {
        allocation_width
    } else {
        frame.as_ref().allocated_width()
    };
    let scale = frame.as_ref().scale_factor().max(1);
    (width.max(0) * scale).max(1120)
}

fn update_screenshot_counter(stack_key: usize, index: usize) {
    let counter = SCREENSHOT_STACKS.with(|stacks| {
        stacks
            .borrow()
            .get(&stack_key)
            .and_then(|state| state.counter.as_ref())
            .and_then(|weak| weak.upgrade())
    });
    if let Some(counter) = counter {
        let total = SCREENSHOT_STACKS.with(|stacks| {
            stacks
                .borrow()
                .get(&stack_key)
                .map(|state| state.frames.len())
                .unwrap_or(0)
        });
        if total > 0 {
            counter.set_text(&format!("{} / {}", index + 1, total));
        }
    }
}

fn frame_key_from_widget(widget: &impl IsA<gtk::Widget>) -> usize {
    widget.as_ref().as_ptr() as usize
}

fn settle_initial_screenshot(frame_key: usize) {
    SCREENSHOT_SLIDES.with(|slides| {
        if let Some(slide) = slides.borrow_mut().get_mut(&frame_key) {
            slide.initial_gate_pending = false;
            slide.initial_gate_settled = true;
        }
    });
}

fn fit_screenshot_frame(frame_key: usize, allocation_width: i32) {
    let (frame_widget, image, master, previous) = SCREENSHOT_SLIDES.with(|slides| {
        let slides = slides.borrow();
        let Some(slide) = slides.get(&frame_key) else {
            return (None, None, None, None);
        };
        let Some(frame) = slide.frame.upgrade() else {
            return (None, None, None, None);
        };
        let Some(image) = slide.image.upgrade() else {
            return (None, None, None, None);
        };
        (
            Some(frame),
            Some(image),
            slide.master.clone(),
            slide.display_size,
        )
    });
    let (Some(frame), Some(image), Some(master), previous) = (frame_widget, image, master, previous)
    else {
        return;
    };
    let mut width = if allocation_width != 0 {
        allocation_width
    } else {
        frame.allocated_width()
    };
    if width <= 1 {
        if let Some(owner) = frame.ancestor(gtk::ScrolledWindow::static_type()) {
            width = owner.allocated_width();
        }
    }
    if width <= 1 {
        SCREENSHOT_SLIDES.with(|slides| {
            if let Some(slide) = slides.borrow_mut().get_mut(&frame_key) {
                slide.display_size = None;
            }
        });
        image.set_from_pixbuf(Some(&master));
        return;
    }
    let available_width = (width - 4).max(1);
    let source_width = master.width().max(1);
    let source_height = master.height().max(1);
    let scale = (760.0 / source_width as f64)
        .min(430.0 / source_height as f64)
        .min(available_width as f64 / source_width as f64)
        .min(1.0)
        .max(0.0);
    let target_width = ((source_width as f64 * scale) as i32).max(1);
    let target_height = ((source_height as f64 * scale) as i32).max(1);
    if previous == Some((target_width, target_height)) {
        return;
    }
    let displayed = if target_width == source_width && target_height == source_height {
        Some(master)
    } else {
        master.scale_simple(target_width, target_height, gdk_pixbuf::InterpType::Bilinear)
    };
    let Some(displayed) = displayed else {
        return;
    };
    SCREENSHOT_SLIDES.with(|slides| {
        if let Some(slide) = slides.borrow_mut().get_mut(&frame_key) {
            slide.fitting = true;
        }
    });
    image.set_from_pixbuf(Some(&displayed));
    SCREENSHOT_SLIDES.with(|slides| {
        if let Some(slide) = slides.borrow_mut().get_mut(&frame_key) {
            slide.fitting = false;
            slide.display_size = Some((target_width, target_height));
        }
    });
}

fn request_screenshot_frame(
    frame_key: usize,
    variant: &ScreenshotVariant,
    initial: bool,
) -> i32 {
    let (image, overlay, was_initial_pending, decode_token) = SCREENSHOT_SLIDES.with(|slides| {
        let mut slides = slides.borrow_mut();
        let Some(slide) = slides.get_mut(&frame_key) else {
            return (None, None, false, 0);
        };
        if slide.requested_url == variant.url && initial {
            // Preserve the previous binding without a redundant request.
        }
        if initial && is_remote_url(&variant.url) && !slide.initial_gate_settled {
            slide.initial_gate_pending = true;
            slide.initial_gate_settled = false;
        }
        slide.requested_url = variant.url.clone();
        slide.decode_token = slide.decode_token.wrapping_add(1).max(1);
        (
            slide.image.upgrade(),
            slide.overlay.upgrade(),
            slide.initial_gate_pending,
            slide.decode_token,
        )
    });
    let (Some(image), Some(overlay)) = (image, overlay) else {
        return 3;
    };

    let needs_spinner = is_remote_url(&variant.url);
    if needs_spinner {
        let spinner_exists = SCREENSHOT_SLIDES.with(|slides| {
            slides
                .borrow()
                .get(&frame_key)
                .and_then(|slide| slide.spinner.as_ref())
                .is_some()
        });
        if !spinner_exists {
            let spinner = gtk::Spinner::new();
            spinner.set_halign(gtk::Align::Center);
            spinner.set_valign(gtk::Align::Center);
            spinner.set_widget_name(&format!("linuxtoys-screenshot-spinner-{frame_key}"));
            spinner.set_no_show_all(false);
            overlay.add_overlay(&spinner);
            spinner.connect_show(|_| {});
            spinner.connect_notify_local(Some("visible"), move |spinner, _| {
                if !spinner.is_visible() {
                    settle_initial_screenshot(frame_key);
                }
            });
            if let Some(overlays) = overlay.children().first() {
                let _ = overlays;
            }
            SCREENSHOT_SLIDES.with(|slides| {
                if let Some(slide) = slides.borrow_mut().get_mut(&frame_key) {
                    slide.spinner = Some(spinner);
                }
            });
            overlay.show_all();
        }
    }
    let spinner = SCREENSHOT_SLIDES.with(|slides| {
        slides
            .borrow()
            .get(&frame_key)
            .and_then(|slide| slide.spinner.clone())
    });
    if let Some(spinner) = spinner.as_ref() {
        if needs_spinner {
            spinner.show();
            spinner.start();
        }
    }
    let ok = if needs_spinner {
        request_remote_screenshot_frame(frame_key, decode_token, &variant.url, &image)
    } else {
        let c_url = match std::ffi::CString::new(variant.url.as_str()) {
            Ok(value) => value,
            Err(_) => return 3,
        };
        let image_widget: gtk::Widget = image.clone().upcast();
        let image_ptr = image_widget.as_ptr() as *mut gtk::ffi::GtkWidget;
        let spinner_widget = spinner
            .as_ref()
            .map(|spinner| spinner.clone().upcast::<gtk::Widget>());
        let spinner_ptr = spinner_widget
            .as_ref()
            .map(|widget| widget.as_ptr() as *mut gtk::ffi::GtkWidget)
            .unwrap_or(std::ptr::null_mut());
        unsafe { lt_gui_set_scaled_image_source(image_ptr, c_url.as_ptr(), 760, 430, spinner_ptr) }
    };
    if !ok {
        hide_screenshot_spinner(frame_key);
        if was_initial_pending {
            settle_initial_screenshot(frame_key);
        }
        return 2;
    }
    // A cached screenshot applies synchronously and hides the spinner; a local
    // source has no spinner and no initial gate. Remote misses/uncached decodes
    // keep the spinner until the worker result is applied.
    if was_initial_pending && spinner.is_none() {
        settle_initial_screenshot(frame_key);
    }
    0
}

fn request_remote_screenshot_frame(
    frame_key: usize,
    decode_token: u64,
    url: &str,
    image: &gtk::Image,
) -> bool {
    const WIDTH: i32 = 760;
    const HEIGHT: i32 = 430;
    clear_remote_binding(widget_key(image));
    let Some(target) = screenshot_cache_path(url) else {
        return false;
    };
    if target.is_file() {
        let target_path = target.to_string_lossy();
        if let Some(pixbuf) = cached_screenshot_scaled(target_path.as_ref(), WIDTH, HEIGHT) {
            apply_image_pixbuf(image, &pixbuf);
            hide_screenshot_spinner(frame_key);
            return true;
        }
        // Cached originals can be multi-megapixel PNGs; decode off the GTK
        // thread and keep the spinner until the pixbuf is applied.
        enqueue_screenshot_decode(frame_key, decode_token, target, WIDTH, HEIGHT);
        return true;
    }
    let spinner = SCREENSHOT_SLIDES.with(|slides| {
        slides
            .borrow()
            .get(&frame_key)
            .and_then(|slide| slide.spinner.clone())
    });
    let spinner_widget: Option<gtk::Widget> = spinner
        .as_ref()
        .map(|widget| widget.clone().upcast::<gtk::Widget>());
    let spinner_weak = spinner_widget
        .as_ref()
        .map(|widget| widget.downgrade());
    bind_remote_image_impl(
        image,
        url,
        WIDTH,
        HEIGHT,
        RemoteSourceKind::Screenshot,
        spinner_weak,
    )
}

fn ensure_screenshot_frame_loaded(frame_key: usize, initial: bool) -> bool {
    let (variants, frame, already) = SCREENSHOT_SLIDES.with(|slides| {
        let slides = slides.borrow();
        let Some(slide) = slides.get(&frame_key) else {
            return (Vec::new(), None, false);
        };
        (
            slide.variants.clone(),
            slide.frame.upgrade(),
            !slide.requested_url.is_empty() && !initial,
        )
    });
    if already {
        return true;
    }
    let Some(frame) = frame else {
        return false;
    };
    if variants.is_empty() {
        return false;
    }
    let target = screenshot_target_width(&frame, 0);
    let Some(variant) = choose_screenshot_variant(&variants, target) else {
        return false;
    };
    if !screenshot_format_supported(&variant.url) {
        return false;
    }
    request_screenshot_frame(frame_key, &variant, initial) == 0
}

fn on_screenshot_frame_allocated(frame_key: usize, width: i32) {
    fit_screenshot_frame(frame_key, width);
}

// Decoding and scaling a cached AppStream screenshot (often a multi-megapixel
// PNG) takes tens to hundreds of milliseconds with GdkPixbuf. Doing that work
// on the GTK thread inside the app-page map handler stalled the page
// transition; decode on small workers and hand the finished pixel bytes back
// through the main loop instead. Workers only touch GdkPixbuf, never GTK.
#[derive(Clone, Copy)]
enum DecodeTarget {
    Screenshot { frame_key: usize, token: u64 },
    Icon { image_key: usize, token: u64 },
}

struct ScreenshotDecodeJob {
    target: DecodeTarget,
    path: PathBuf,
    width: i32,
    height: i32,
}

struct DecodedScreenshot {
    bytes: glib::Bytes,
    width: i32,
    height: i32,
    rowstride: i32,
    has_alpha: bool,
    bits_per_sample: i32,
}

struct ScreenshotDecodeResult {
    target: DecodeTarget,
    path: PathBuf,
    width: i32,
    height: i32,
    decoded: Option<DecodedScreenshot>,
}

struct ScreenshotDecodeQueue {
    pending: Mutex<VecDeque<ScreenshotDecodeJob>>,
    ready: Condvar,
}

struct ScreenshotDecodePool {
    queue: Arc<ScreenshotDecodeQueue>,
    results: Mutex<mpsc::Receiver<ScreenshotDecodeResult>>,
    _workers: Vec<std::thread::JoinHandle<()>>,
}

const SCREENSHOT_DECODE_WORKERS: usize = 2;
const SCREENSHOT_DECODE_POLL_MS: u64 = 10;

static SCREENSHOT_DECODE_POOL: OnceLock<ScreenshotDecodePool> = OnceLock::new();
static SCREENSHOT_DECODE_INFLIGHT: AtomicU64 = AtomicU64::new(0);
static SCREENSHOT_DECODE_POLL_SCHEDULED: AtomicBool = AtomicBool::new(false);

fn run_screenshot_decode_worker(
    queue: Arc<ScreenshotDecodeQueue>,
    sender: mpsc::Sender<ScreenshotDecodeResult>,
) {
    loop {
        let job = {
            let mut pending = queue
                .pending
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            while pending.is_empty() {
                pending = queue
                    .ready
                    .wait(pending)
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
            }
            pending.pop_front()
        };
        let Some(job) = job else {
            continue;
        };
        let decoded = (|| {
            let path = job.path.to_string_lossy();
            let pixbuf = load_scaled_uncached(path.as_ref(), job.width, job.height)?;
            Some(DecodedScreenshot {
                bytes: pixbuf.read_pixel_bytes(),
                width: pixbuf.width(),
                height: pixbuf.height(),
                rowstride: pixbuf.rowstride(),
                has_alpha: pixbuf.has_alpha(),
                bits_per_sample: pixbuf.bits_per_sample(),
            })
        })();
        let _ = sender.send(ScreenshotDecodeResult {
            target: job.target,
            path: job.path,
            width: job.width,
            height: job.height,
            decoded,
        });
    }
}

fn screenshot_decode_pool() -> &'static ScreenshotDecodePool {
    SCREENSHOT_DECODE_POOL.get_or_init(|| {
        let queue = Arc::new(ScreenshotDecodeQueue {
            pending: Mutex::new(VecDeque::new()),
            ready: Condvar::new(),
        });
        let (result_tx, results) = mpsc::channel();
        let mut workers = Vec::with_capacity(SCREENSHOT_DECODE_WORKERS);
        for _ in 0..SCREENSHOT_DECODE_WORKERS {
            let worker_queue = Arc::clone(&queue);
            let sender = result_tx.clone();
            workers.push(
                std::thread::Builder::new()
                    .name("linuxtoys-screenshot-decode".to_string())
                    .spawn(move || run_screenshot_decode_worker(worker_queue, sender))
                    .expect("failed to start LinuxToys screenshot decode worker"),
            );
        }
        ScreenshotDecodePool {
            queue,
            results: Mutex::new(results),
            _workers: workers,
        }
    })
}

fn enqueue_decode(target: DecodeTarget, path: PathBuf, width: i32, height: i32) {
    let pool = screenshot_decode_pool();
    {
        let mut pending = pool
            .queue
            .pending
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        pending.push_back(ScreenshotDecodeJob {
            target,
            path,
            width,
            height,
        });
    }
    SCREENSHOT_DECODE_INFLIGHT.fetch_add(1, Ordering::AcqRel);
    pool.queue.ready.notify_one();
    schedule_screenshot_decode_poll();
}

fn enqueue_screenshot_decode(
    frame_key: usize,
    token: u64,
    path: PathBuf,
    width: i32,
    height: i32,
) {
    enqueue_decode(
        DecodeTarget::Screenshot { frame_key, token },
        path,
        width,
        height,
    );
}

fn hide_screenshot_spinner(frame_key: usize) {
    let spinner = SCREENSHOT_SLIDES.with(|slides| {
        slides
            .borrow()
            .get(&frame_key)
            .and_then(|slide| slide.spinner.clone())
    });
    if let Some(spinner) = spinner {
        spinner.stop();
        spinner.set_no_show_all(true);
        spinner.hide();
    }
}

fn apply_decoded_screenshot(result: ScreenshotDecodeResult) {
    let (frame_key, token) = match result.target {
        DecodeTarget::Screenshot { frame_key, token } => (frame_key, token),
        DecodeTarget::Icon { .. } => return,
    };
    let token_matches = SCREENSHOT_SLIDES.with(|slides| {
        slides
            .borrow()
            .get(&frame_key)
            .is_some_and(|slide| slide.decode_token == token)
    });
    if !token_matches {
        // A newer request (or a destroyed page) owns this frame now.
        return;
    }
    let Some(decoded) = result.decoded else {
        hide_screenshot_spinner(frame_key);
        return;
    };
    let pixbuf = Pixbuf::from_bytes(
        &decoded.bytes,
        gdk_pixbuf::Colorspace::Rgb,
        decoded.has_alpha,
        decoded.bits_per_sample,
        decoded.width,
        decoded.height,
        decoded.rowstride,
    );
    let path = result.path.to_string_lossy();
    store_screenshot_scaled(path.as_ref(), result.width, result.height, &pixbuf);
    apply_screenshot_pixbuf(frame_key, Some(pixbuf));
    hide_screenshot_spinner(frame_key);
}

struct IconDecodeState {
    token: u64,
    image: glib::WeakRef<gtk::Image>,
    width: i32,
    height: i32,
}

thread_local! {
    static ICON_DECODE_STATES: RefCell<HashMap<usize, IconDecodeState>> =
        RefCell::new(HashMap::new());
}

static NEXT_ICON_DECODE_TOKEN: AtomicU64 = AtomicU64::new(1);

fn apply_decoded_icon(result: ScreenshotDecodeResult) {
    let (image_key, token) = match result.target {
        DecodeTarget::Icon { image_key, token } => (image_key, token),
        DecodeTarget::Screenshot { .. } => return,
    };
    let binding = ICON_DECODE_STATES.with(|states| {
        let mut states = states.borrow_mut();
        let Some(state) = states.get(&image_key) else {
            return None;
        };
        if state.token != token {
            return None;
        }
        let image = state.image.upgrade();
        let size = (state.width, state.height);
        if image.is_none() {
            states.remove(&image_key);
            return None;
        }
        states.remove(&image_key);
        Some((image.unwrap(), size))
    });
    let Some((image, (width, height))) = binding else {
        return;
    };
    let Some(decoded) = result.decoded else {
        return;
    };
    let pixbuf = Pixbuf::from_bytes(
        &decoded.bytes,
        gdk_pixbuf::Colorspace::Rgb,
        decoded.has_alpha,
        decoded.bits_per_sample,
        decoded.width,
        decoded.height,
        decoded.rowstride,
    );
    let path = result.path.to_string_lossy();
    store_scaled(path.as_ref(), width, height, &pixbuf);
    apply_image_pixbuf(&image, &pixbuf);
}

fn apply_decoded_result(result: ScreenshotDecodeResult) {
    match result.target {
        DecodeTarget::Screenshot { .. } => apply_decoded_screenshot(result),
        DecodeTarget::Icon { .. } => apply_decoded_icon(result),
    }
}

fn poll_screenshot_decodes() -> bool {
    let results = screenshot_decode_pool()
        .results
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    loop {
        match results.try_recv() {
            Ok(result) => {
                SCREENSHOT_DECODE_INFLIGHT.fetch_sub(1, Ordering::AcqRel);
                apply_decoded_result(result);
            }
            Err(mpsc::TryRecvError::Empty) | Err(mpsc::TryRecvError::Disconnected) => break,
        }
    }
    SCREENSHOT_DECODE_INFLIGHT.load(Ordering::Acquire) > 0
}

fn schedule_screenshot_decode_poll() {
    if SCREENSHOT_DECODE_POLL_SCHEDULED.swap(true, Ordering::AcqRel) {
        return;
    }
    glib::timeout_add_local(Duration::from_millis(SCREENSHOT_DECODE_POLL_MS), || {
        if poll_screenshot_decodes() {
            glib::ControlFlow::Continue
        } else {
            SCREENSHOT_DECODE_POLL_SCHEDULED.store(false, Ordering::Release);
            glib::ControlFlow::Break
        }
    });
}

fn on_screenshot_stack_visible_changed(stack_key: usize, name: &str) {
    let Some(index) = name.strip_prefix("shot_").and_then(|value| value.parse::<usize>().ok()) else {
        return;
    };
    let frame_key = SCREENSHOT_STACKS.with(|stacks| {
        let mut stacks = stacks.borrow_mut();
        let Some(state) = stacks.get_mut(&stack_key) else {
            return None;
        };
        if index >= state.frames.len() {
            return None;
        }
        state.index = index;
        Some(state.frames[index])
    });
    if let Some(frame_key) = frame_key {
        update_screenshot_counter(stack_key, index);
        let _ = ensure_screenshot_frame_loaded(frame_key, false);
        sync_lightbox_to_visible_frame();
    }
}

fn screenshot_frame_key_for_image(image: &gtk::Image) -> Option<usize> {
    let image_ptr = image.as_ptr() as usize;
    SCREENSHOT_SLIDES.with(|slides| {
        slides.borrow().iter().find_map(|(frame_key, slide)| {
            slide
                .image
                .upgrade()
                .is_some_and(|candidate| candidate.as_ptr() as usize == image_ptr)
                .then_some(*frame_key)
        })
    })
}

fn apply_screenshot_pixbuf(frame_key: usize, pixbuf: Option<Pixbuf>) {
    let fitting = SCREENSHOT_SLIDES.with(|slides| {
        let mut slides = slides.borrow_mut();
        let Some(slide) = slides.get_mut(&frame_key) else {
            return true;
        };
        if slide.fitting {
            return true;
        }
        slide.master = pixbuf;
        slide.display_size = None;
        false
    });
    if !fitting {
        fit_screenshot_frame(frame_key, 0);
    }
}

fn register_screenshot_frame(
    stack: &WidthNeutralStack,
    frame: &WidthNeutralFrame,
    image: &gtk::Image,
    overlay: &gtk::Overlay,
    click_box: &gtk::EventBox,
    variants: Vec<ScreenshotVariant>,
    index: usize,
) -> usize {
    let frame_key = frame_key_from_widget(frame);
    SCREENSHOT_SLIDES.with(|slides| {
        slides.borrow_mut().insert(
            frame_key,
            ScreenshotSlide {
                frame: frame.downgrade(),
                image: image.downgrade(),
                overlay: overlay.downgrade(),
                spinner: None,
                variants,
                requested_url: String::new(),
                decode_token: 0,
                master: None,
                display_size: None,
                fitting: false,
                initial_gate_pending: false,
                initial_gate_settled: false,
            },
        );
    });
    frame.connect_size_allocate(move |_, allocation| {
        on_screenshot_frame_allocated(frame_key, allocation.width());
    });
    click_box.connect_realize(|widget| {
        if let Some(window) = widget.window() {
            let display = window.display();
            if let Some(cursor) = gdk::Cursor::from_name(&display, "zoom-in")
                .or_else(|| gdk::Cursor::from_name(&display, "pointer"))
            {
                window.set_cursor(Some(&cursor));
            }
        }
    });
    {
        let widget: gtk::Widget = click_box.clone().upcast();
        click_box.connect_focus_in_event(move |_, _| {
            widget.style_context().add_class("linuxtoys-screenshot-canvas-focus");
            glib::Propagation::Proceed
        });
    }
    {
        let widget: gtk::Widget = click_box.clone().upcast();
        click_box.connect_focus_out_event(move |_, _| {
            widget.style_context().remove_class("linuxtoys-screenshot-canvas-focus");
            glib::Propagation::Proceed
        });
    }
    click_box.connect_button_press_event(move |_, event| {
        if event.event_type() == gdk::EventType::ButtonPress && event.button() == 1 {
            open_screenshot_lightbox(frame_key);
            glib::Propagation::Stop
        } else {
            glib::Propagation::Proceed
        }
    });
    let stack_weak = stack.downgrade();
    click_box.connect_destroy(move |_| {
        SCREENSHOT_SLIDES.with(|slides| {
            slides.borrow_mut().remove(&frame_key);
        });
        if let Some(stack) = stack_weak.upgrade() {
            let stack_key = stack.as_ptr() as usize;
            SCREENSHOT_STACKS.with(|stacks| {
                if let Some(state) = stacks.borrow_mut().get_mut(&stack_key) {
                    state.frames.retain(|key| *key != frame_key);
                }
            });
        }
    });
    let _ = index;
    frame_key
}

fn find_named_descendant(widget: &gtk::Widget, name: &str) -> Option<gtk::Widget> {
    if widget.widget_name() == name {
        return Some(widget.clone());
    }
    if let Some(container) = widget.downcast_ref::<gtk::Container>() {
        for child in container.children() {
            if let Some(found) = find_named_descendant(&child, name) {
                return Some(found);
            }
        }
    }
    None
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_build_screenshot_viewer(
    outer: *mut gtk::ffi::GtkWidget,
    specs_json: *const c_char,
    zoom_tooltip: *const c_char,
    previous_tooltip: *const c_char,
    next_tooltip: *const c_char,
) -> i32 {
    ensure_gtk_initialized();
    if outer.is_null() || specs_json.is_null() {
        return 0;
    }
    let outer_widget: gtk::Widget = from_glib_none(outer);
    let outer = match outer_widget.downcast::<gtk::Box>() {
        Ok(value) => value,
        Err(_) => return 0,
    };
    let parsed: serde_json::Value = match serde_json::from_str(&cstr(specs_json)) {
        Ok(value) => value,
        Err(_) => return 0,
    };
    let screenshots = match parsed.as_array() {
        Some(items) => items,
        None => return 0,
    };

    let stack: WidthNeutralStack = glib::Object::builder().build();
    stack.set_hexpand(true);
    stack.set_transition_duration(220);
    stack.set_widget_name("linuxtoys-screenshot-stack");
    let stack_widget: gtk::Widget = stack.clone().upcast();
    stack_widget.set_widget_name("linuxtoys-screenshot-stack");

    let mut frame_keys = Vec::new();
    let mut valid_count = 0usize;
    for screenshot in screenshots {
        let mut variants = screenshot_variants_from_json(screenshot);
        variants.retain(|variant| screenshot_format_supported(&variant.url));
        if variants.is_empty() {
            continue;
        }
        if choose_screenshot_variant(&variants, 1120).is_none() {
            continue;
        }
        let frame: WidthNeutralFrame = glib::Object::builder().build();
        frame.set_hexpand(true);
        frame.style_context().add_class("linuxtoys-screenshot-frame");
        let overlay = gtk::Overlay::new();
        overlay.set_hexpand(true);
        overlay.set_vexpand(true);
        let image = gtk::Image::new();
        image.set_halign(gtk::Align::Center);
        image.set_valign(gtk::Align::Center);
        overlay.add(&image);
        frame.add(&overlay);
        let click_box = gtk::EventBox::new();
        click_box.add(&frame);
        click_box.set_tooltip_text(Some(&cstr(zoom_tooltip)));
        click_box.set_can_focus(true);
        click_box
            .style_context()
            .add_class("linuxtoys-screenshot-canvas");
        let frame_key = register_screenshot_frame(
            &stack,
            &frame,
            &image,
            &overlay,
            &click_box,
            variants,
            valid_count,
        );
        let name = format!("shot_{valid_count}");
        stack.add_named(&click_box, &name);
        frame_keys.push(frame_key);
        valid_count += 1;
    }
    if valid_count == 0 {
        return 0;
    }
    stack.show_all();
    el8_set_visible_name(&stack, "shot_0");

    let stack_key = stack.as_ptr() as usize;
    SCREENSHOT_STACKS.with(|stacks| {
        stacks.borrow_mut().insert(
            stack_key,
            ScreenshotStackState {
                counter: None,
                frames: frame_keys.clone(),
                index: 0,
            },
        );
    });
    let _ = ensure_screenshot_frame_loaded(frame_keys[0], true);

    let cleanup_keys = frame_keys.clone();
    stack_widget.connect_destroy(move |_| {
        SCREENSHOT_SLIDES.with(|slides| {
            let mut slides = slides.borrow_mut();
            for key in &cleanup_keys {
                slides.remove(key);
            }
        });
        SCREENSHOT_STACKS.with(|stacks| {
            stacks.borrow_mut().remove(&stack_key);
        });
    });
    stack.connect_notify_local(Some("visible-child"), move |stack, _| {
        if let Some(name) = stack.visible_child_name() {
            on_screenshot_stack_visible_changed(stack_key, &name);
        }
    });

    let spec = LtGuiScreenshotChromeSpec {
        previous_tooltip: previous_tooltip,
        next_tooltip: next_tooltip,
    };
    let stack_raw: gtk::Widget = stack.clone().upcast();
    let stack_ptr = stack_raw.as_ptr() as *mut gtk::ffi::GtkWidget;
    let outer_raw: gtk::Widget = outer.clone().upcast();
    let outer_ptr = outer_raw.as_ptr() as *mut gtk::ffi::GtkWidget;
    if !lt_gui_populate_screenshot_chrome(outer_ptr, stack_ptr, &spec) {
        return 0;
    }
    let outer_desc: gtk::Widget = outer.clone().upcast();
    if let Some(counter) = find_named_descendant(&outer_desc, "linuxtoys-screenshot-counter")
        .and_then(|widget| widget.downcast::<gtk::Label>().ok())
    {
        SCREENSHOT_STACKS.with(|stacks| {
            if let Some(state) = stacks.borrow_mut().get_mut(&stack_key) {
                state.counter = Some(counter.downgrade());
            }
        });
    }
    update_screenshot_counter(stack_key, 0);
    valid_count as i32
}

fn el8_set_visible_name(stack: &WidthNeutralStack, name: &str) {
    stack.set_visible_child_name(name);
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_screenshot_cycle(
    stack_ptr: *mut gtk::ffi::GtkWidget,
    direction: i32,
) -> bool {
    ensure_gtk_initialized();
    if stack_ptr.is_null() {
        return false;
    }
    let widget: gtk::Widget = from_glib_none(stack_ptr);
    let stack = match widget.downcast::<WidthNeutralStack>() {
        Ok(value) => value,
        Err(_) => return false,
    };
    let stack_key = stack.as_ptr() as usize;
    let (current, total) = SCREENSHOT_STACKS.with(|stacks| {
        stacks
            .borrow()
            .get(&stack_key)
            .map(|state| (state.index, state.frames.len()))
            .unwrap_or((0, 0))
    });
    if total <= 1 {
        return false;
    }
    let next = if direction < 0 {
        (current + total - 1) % total
    } else {
        (current + 1) % total
    };
    stack.set_visible_child_name(&format!("shot_{next}"));
    true
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_screenshot_frame_allocate(
    frame_ptr: *mut gtk::ffi::GtkWidget,
    allocation_width: i32,
    allow_variant_change: bool,
) -> bool {
    ensure_gtk_initialized();
    if frame_ptr.is_null() {
        return false;
    }
    let widget: gtk::Widget = from_glib_none(frame_ptr);
    let frame = match widget.downcast::<WidthNeutralFrame>() {
        Ok(value) => value,
        Err(_) => return false,
    };
    let frame_key = frame.as_ptr() as usize;
    fit_screenshot_frame(frame_key, allocation_width);
    if !allow_variant_change {
        return true;
    }
    let (variants, requested) = SCREENSHOT_SLIDES.with(|slides| {
        slides
            .borrow()
            .get(&frame_key)
            .map(|slide| (slide.variants.clone(), slide.requested_url.clone()))
            .unwrap_or_default()
    });
    if requested.is_empty() || variants.is_empty() {
        return false;
    }
    let target = screenshot_target_width(&frame, allocation_width);
    let Some(variant) = choose_screenshot_variant(&variants, target) else {
        return false;
    };
    if variant.url == requested || !screenshot_format_supported(&variant.url) {
        return false;
    }
    request_screenshot_frame(frame_key, &variant, false) == 0
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_screenshot_fit(
    frame_ptr: *mut gtk::ffi::GtkWidget,
    allocation_width: i32,
) -> bool {
    ensure_gtk_initialized();
    if frame_ptr.is_null() {
        return false;
    }
    let widget: gtk::Widget = from_glib_none(frame_ptr);
    let frame = match widget.downcast::<WidthNeutralFrame>() {
        Ok(value) => value,
        Err(_) => return false,
    };
    fit_screenshot_frame(frame.as_ptr() as usize, allocation_width);
    true
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_screenshot_ensure_loaded(
    frame_ptr: *mut gtk::ffi::GtkWidget,
    initial: bool,
) -> bool {
    ensure_gtk_initialized();
    if frame_ptr.is_null() {
        return false;
    }
    let widget: gtk::Widget = from_glib_none(frame_ptr);
    let frame = match widget.downcast::<WidthNeutralFrame>() {
        Ok(value) => value,
        Err(_) => return false,
    };
    ensure_screenshot_frame_loaded(frame.as_ptr() as usize, initial)
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_screenshot_initial_pending(
    frame_ptr: *mut gtk::ffi::GtkWidget,
) -> bool {
    if frame_ptr.is_null() {
        return false;
    }
    let widget: gtk::Widget = from_glib_none(frame_ptr);
    SCREENSHOT_SLIDES.with(|slides| {
        slides
            .borrow()
            .get(&(widget.as_ptr() as usize))
            .is_some_and(|slide| slide.initial_gate_pending)
    })
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_screenshot_register_clicked(
    frame_ptr: *mut gtk::ffi::GtkWidget,
    _callback: *const std::ffi::c_void,
    _data: *mut std::ffi::c_void,
) -> bool {
    // Kept as a compatibility hook: clicks are handled natively by the frame.
    ensure_gtk_initialized();
    if frame_ptr.is_null() {
        return false;
    }
    let widget: gtk::Widget = from_glib_none(frame_ptr);
    let frame = match widget.downcast::<WidthNeutralFrame>() {
        Ok(value) => value,
        Err(_) => return false,
    };
    let key = frame.as_ptr() as usize;
    SCREENSHOT_SLIDES.with(|slides| slides.borrow().contains_key(&key))
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_screenshot_update_counter(
    stack_ptr: *mut gtk::ffi::GtkWidget,
) -> bool {
    ensure_gtk_initialized();
    if stack_ptr.is_null() {
        return false;
    }
    let widget: gtk::Widget = from_glib_none(stack_ptr);
    let stack = match widget.downcast::<WidthNeutralStack>() {
        Ok(value) => value,
        Err(_) => return false,
    };
    let stack_key = stack.as_ptr() as usize;
    let index = SCREENSHOT_STACKS.with(|stacks| {
        stacks
            .borrow()
            .get(&stack_key)
            .map(|state| state.index)
            .unwrap_or(0)
    });
    update_screenshot_counter(stack_key, index);
    true
}

// --- Lightbox --------------------------------------------------------------

fn refresh_lightbox_display(width: i32, height: i32) {
    let (state_image, pixbuf, previous, key) = LIGHTBOX_STATE.with(|state| {
        let state = state.borrow();
        let Some(state) = state.as_ref() else {
            return (None, None, None, None);
        };
        (
            Some(state.image.clone()),
            state.pixbuf.clone(),
            state.scaled.clone(),
            state.scaled_key,
        )
    });
    let (Some(image), Some(pixbuf)) = (state_image, pixbuf) else {
        return;
    };
    let area_width = if width > 64 {
        width
    } else {
        image.allocated_width()
    };
    let area_height = if height > 64 {
        height
    } else {
        image.allocated_height()
    };
    if area_width <= 64 || area_height <= 64 {
        let _ = previous;
        return;
    }
    let source_width = pixbuf.width().max(1);
    let source_height = pixbuf.height().max(1);
    let scale = (area_width as f64 / source_width as f64)
        .min(area_height as f64 / source_height as f64)
        .min(2.0)
        .max(0.01);
    let target_width = ((source_width as f64 * scale) as i32).max(1);
    let target_height = ((source_height as f64 * scale) as i32).max(1);
    let target_key = (pixbuf.as_ptr() as usize, target_width, target_height);
    if key == Some(target_key) {
        return;
    }
    let displayed = if target_width == source_width && target_height == source_height {
        pixbuf
    } else {
        match pixbuf.scale_simple(target_width, target_height, gdk_pixbuf::InterpType::Bilinear) {
            Some(value) => value,
            None => return,
        }
    };
    image.set_from_pixbuf(Some(&displayed));
    LIGHTBOX_STATE.with(|state| {
        if let Some(state) = state.borrow_mut().as_mut() {
            state.scaled = Some(displayed);
            state.scaled_key = Some(target_key);
        }
    });
}

fn apply_lightbox_pixbuf(pixbuf: Pixbuf, request_id: u64) {
    let applied = LIGHTBOX_STATE.with(|state| {
        let mut state = state.borrow_mut();
        let Some(state) = state.as_mut() else {
            return false;
        };
        if state.request_id != request_id || !state.overlay.is_visible() {
            return false;
        }
        state.pixbuf = Some(pixbuf);
        state.scaled = None;
        state.scaled_key = None;
        true
    });
    if applied {
        refresh_lightbox_display(0, 0);
    }
}

fn finish_lightbox_request(target: &Path, request_id: u64, success: bool) {
    if !success {
        return;
    }
    if let Ok(pixbuf) = Pixbuf::from_file(target) {
        apply_lightbox_pixbuf(pixbuf, request_id);
    }
}

fn process_lightbox_fetch_result(result: &RemoteFetchResult) {
    let pending = LIGHTBOX_PENDING.with(|pending| pending.borrow_mut().remove(&result.target));
    let Some(pending) = pending else {
        return;
    };
    if pending.request_id == 0 {
        return;
    }
    finish_lightbox_request(&result.target, pending.request_id, result.success);
}

fn queue_lightbox_fullres(url: String, request_id: u64) {
    if url.is_empty() || request_id == 0 {
        return;
    }
    if !is_remote_image(&url) {
        if let Some(target) = screenshot_cache_path(&url).or_else(|| Some(PathBuf::from(&url))) {
            let _ = target;
        }
        if let Ok(pixbuf) = Pixbuf::from_file(&url) {
            apply_lightbox_pixbuf(pixbuf, request_id);
        }
        return;
    }
    let Some(target) = screenshot_cache_path(&url) else {
        return;
    };
    if target.exists() {
        finish_lightbox_request(&target, request_id, true);
        return;
    }
    let already_pending = LIGHTBOX_PENDING.with(|pending| pending.borrow().contains_key(&target));
    LIGHTBOX_PENDING.with(|pending| {
        pending.borrow_mut().insert(
            target.clone(),
            LightboxPending { request_id },
        );
    });
    if already_pending {
        return;
    }
    let normal_pending = PENDING_REMOTE_FETCHES.with(|fetches| {
        fetches
            .borrow()
            .get(&target)
            .map(|fetch| fetch.id)
            .unwrap_or(0)
    });
    if normal_pending != 0 {
        // The image pipeline is already fetching this exact cached target; its
        // completion will also notify the lightbox.
        return;
    }
    let kind = if is_remote_url(&url) {
        RemoteSourceKind::Screenshot
    } else {
        RemoteSourceKind::Icon
    };
    let id = NEXT_REMOTE_FETCH_ID.fetch_add(1, Ordering::Relaxed);
    let pool = remote_fetch_pool();
    let mut pending = pool
        .jobs
        .pending
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    if pending.len() >= FETCH_QUEUE_CAPACITY {
        drop(pending);
        LIGHTBOX_PENDING.with(|requests| {
            requests.borrow_mut().remove(&target);
        });
        return;
    }
    pending.push_back(RemoteFetchJob {
        id,
        source: url,
        target,
        kind,
    });
    drop(pending);
    pool.jobs.ready.notify_one();
    schedule_remote_poll();
}

fn sync_lightbox_to_visible_frame() {
    let visible = LIGHTBOX_STATE.with(|state| {
        let state = state.borrow();
        state.as_ref().and_then(|state| {
            if state.overlay.is_visible() {
                Some(state.frame_key)
            } else {
                None
            }
        })
    });
    if let Some(Some(frame_key)) = visible {
        open_screenshot_lightbox(frame_key);
    }
}

fn open_screenshot_lightbox(frame_key: usize) {
    let master = SCREENSHOT_SLIDES.with(|slides| {
        slides
            .borrow()
            .get(&frame_key)
            .and_then(|slide| slide.master.clone())
    });
    let Some(master) = master else {
        return;
    };
    let (overlay, image, request_id) = LIGHTBOX_STATE.with(|state| {
        let mut state = state.borrow_mut();
        let Some(state) = state.as_mut() else {
            return (None, None, 0);
        };
        state.frame_key = Some(frame_key);
        state.pixbuf = Some(master);
        state.scaled = None;
        state.scaled_key = None;
        state.request_id = state.request_id.wrapping_add(1).max(1);
        (
            Some(state.overlay.clone()),
            Some(state.image.clone()),
            state.request_id,
        )
    });
    let (Some(overlay), Some(image), request_id) = (overlay, image, request_id) else {
        return;
    };
    let _ = image;
    overlay.set_no_show_all(false);
    overlay.show();
    if let Some(content) = overlay.child() {
        content.set_no_show_all(false);
        content.show_all();
    }
    overlay.grab_focus();
    refresh_lightbox_display(0, 0);
    let source = SCREENSHOT_SLIDES.with(|slides| {
        slides
            .borrow()
            .get(&frame_key)
            .and_then(|slide| slide.master.as_ref())
            .map(|_| ())
    });
    let _ = source;
    // Choose the best available variant using its largest source; the master
    // came from that URL, so re-read the stable highest-resolution variant.
    let fullres_url = SCREENSHOT_SLIDES.with(|slides| {
        slides
            .borrow()
            .get(&frame_key)
            .and_then(|slide| {
                slide
                    .variants
                    .iter()
                    .rev()
                    .find(|variant| screenshot_format_supported(&variant.url))
                    .map(|variant| variant.url.clone())
            })
    });
    if let Some(url) = fullres_url {
        queue_lightbox_fullres(url, request_id);
    }
}

fn close_screenshot_lightbox() {
    let overlay = LIGHTBOX_STATE.with(|state| {
        let mut state = state.borrow_mut();
        if let Some(state) = state.as_mut() {
            state.frame_key = None;
            state.pixbuf = None;
            state.scaled = None;
            state.scaled_key = None;
            state.request_id = state.request_id.wrapping_add(1).max(1);
            Some(state.overlay.clone())
        } else {
            None
        }
    });
    if let Some(overlay) = overlay {
        overlay.hide();
    }
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_screenshot_bind_lightbox(
    overlay_ptr: *mut gtk::ffi::GtkWidget,
    image_ptr: *mut gtk::ffi::GtkWidget,
) -> bool {
    ensure_gtk_initialized();
    if overlay_ptr.is_null() || image_ptr.is_null() {
        return false;
    }
    let overlay_widget: gtk::Widget = from_glib_none(overlay_ptr);
    let image_widget: gtk::Widget = from_glib_none(image_ptr);
    let overlay = match overlay_widget.downcast::<gtk::EventBox>() {
        Ok(value) => value,
        Err(_) => return false,
    };
    let image = match image_widget.downcast::<gtk::Image>() {
        Ok(value) => value,
        Err(_) => return false,
    };
    image.connect_size_allocate(|_image, allocation| {
        refresh_lightbox_display(allocation.width(), allocation.height());
    });
    LIGHTBOX_STATE.with(|state| {
        *state.borrow_mut() = Some(LightboxState {
            overlay,
            image,
            frame_key: None,
            pixbuf: None,
            scaled: None,
            scaled_key: None,
            request_id: 0,
        });
    });
    true
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_screenshot_lightbox_open_frame(
    frame_ptr: *mut gtk::ffi::GtkWidget,
) -> bool {
    ensure_gtk_initialized();
    if frame_ptr.is_null() {
        return false;
    }
    let widget: gtk::Widget = from_glib_none(frame_ptr);
    let frame_key = widget.as_ptr() as usize;
    let valid = SCREENSHOT_SLIDES.with(|slides| slides.borrow().contains_key(&frame_key))
        && LIGHTBOX_STATE.with(|state| state.borrow().is_some());
    if !valid {
        return false;
    }
    open_screenshot_lightbox(frame_key);
    true
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_screenshot_lightbox_open() -> bool {
    let frame_key = LIGHTBOX_STATE.with(|state| {
        state
            .borrow()
            .as_ref()
            .and_then(|state| state.frame_key)
    });
    if let Some(frame_key) = frame_key {
        open_screenshot_lightbox(frame_key);
        true
    } else {
        false
    }
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_screenshot_lightbox_close() -> bool {
    close_screenshot_lightbox();
    true
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_screenshot_lightbox_allocate(width: i32, height: i32) -> bool {
    if !ensure_gtk_initialized_bool() {
        return false;
    }
    refresh_lightbox_display(width, height);
    true
}

fn ensure_gtk_initialized_bool() -> bool {
    true
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_screenshot_lightbox_finish(
    target_ptr: *const c_char,
    request_id: u64,
) -> bool {
    let target = cstr(target_ptr);
    if target.is_empty() {
        return false;
    }
    let (visible, active_request) = LIGHTBOX_STATE.with(|state| {
        state
            .borrow()
            .as_ref()
            .map(|state| (state.overlay.is_visible(), state.request_id))
            .unwrap_or((false, 0))
    });
    if !visible {
        return false;
    }
    let effective_request = if request_id == 0 { active_request } else { request_id };
    if active_request != effective_request {
        return false;
    }
    finish_lightbox_request(Path::new(&target), effective_request, true);
    true
}

#[no_mangle]
pub unsafe extern "C" fn lt_gui_screenshot_lightbox_frame() -> *mut gtk::ffi::GtkWidget {
    LIGHTBOX_STATE.with(|state| {
        let state = state.borrow();
        state.as_ref().and_then(|state| {
            state.frame_key.and_then(|key| {
                SCREENSHOT_SLIDES.with(|slides| {
                    slides
                        .borrow()
                        .get(&key)
                        .and_then(|slide| slide.frame.upgrade())
                        .map(|frame| {
                            let widget: gtk::Widget = frame.upcast();
                            let ptr: *mut gtk::ffi::GtkWidget = widget.to_glib_none().0;
                            ptr
                        })
                })
            })
        })
    })
    .unwrap_or(std::ptr::null_mut())
}
