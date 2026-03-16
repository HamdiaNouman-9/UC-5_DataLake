"""
download.py  — Node 3
─────────────────────────────────────────────────────────────────────────────
Downloads discovered financial documents to a local staging folder.

Parallelised with ThreadPoolExecutor — DOWNLOAD_WORKERS files download
concurrently. A threading lock protects the seen_hashes dedup dict.

Supported formats:  .pdf  .xlsx  .xls  .docx  .doc

Logic per URL:
  0. URL validation       — scheme must be http/https, no private IPs (SSRF)
  1. Pre-flight DB check  — skip if already stored in MSSQL
  2. HEAD request         — confirm Content-Type, check login wall, file size
  3. Extension check      — skip if unsupported format
  4. URL idempotency      — skip if file already on disk
  5. Stream-download      — 3 retries with exponential backoff (2s, 4s, 8s)
  6. Content verification — peek at file bytes to confirm format matches ext
  7. Content hash dedup   — MD5 check; skip if same bytes seen this run
"""

import hashlib
import ipaddress
import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlparse

import requests
import pyodbc

import config
from state import AgentState

# ── Concurrency ───────────────────────────────────────────────────────────────
DOWNLOAD_WORKERS     = 5
PSX_MAX_CONCURRENT   = 2   # PSX throttles hard — limit concurrent PSX downloads

# ── Constants ─────────────────────────────────────────────────────────────────
_TIMEOUT        = 60
_MAX_RETRY      = 3
_BACKOFF        = 2        # base seconds for non-PSX; doubles each retry (2s, 4s, 8s)
_MAX_SIZE_BYTES = 150 * 1024 * 1024   # 150 MB — warn but still download

# PSX-specific retry settings — more patient due to rate limiting / proxy errors
_PSX_MAX_RETRY  = 5
_PSX_BACKOFF    = 5        # 5s, 10s, 20s, 40s, 80s
_PSX_JITTER     = 2        # random jitter 0-2s added to each wait

# Module-level PSX semaphore — shared across all threads in a run
_psx_semaphore = threading.Semaphore(PSX_MAX_CONCURRENT)

_HEADERS = {
    "User-Agent":                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept":                    "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,*/*;q=0.8",
    "Accept-Language":           "en-US,en;q=0.9",
    "Accept-Encoding":           "gzip, deflate, br",
    "Connection":                "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}

_PSX_DOMAINS = ("dps.psx.com.pk", "financials.psx.com.pk")
_PSX_PORTAL  = "https://dps.psx.com.pk"

# URL paths that indicate a login/auth redirect
_LOGIN_PATH_INDICATORS = (
    "/login", "/signin", "/sign-in", "/auth", "/sso",
    "/account", "/session", "/oauth", "/saml",
)

# Magic bytes for each supported format
# Used to verify the actual file content matches the expected extension
_MAGIC_BYTES: dict[str, list[bytes]] = {
    ".pdf":  [b"%PDF"],
    ".xlsx": [b"PK\x03\x04"],                          # zip-based
    ".xls":  [b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"],   # OLE2
    ".docx": [b"PK\x03\x04"],                          # zip-based
    ".doc":  [b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"],   # OLE2
}

# HTML indicators — if file starts with these it's a login wall or error page
_HTML_INDICATORS = (
    b"<!doctype", b"<!DOCTYPE",
    b"<html",     b"<HTML",
    b"<head",     b"<HEAD",
)

# Private IP ranges for SSRF protection
_PRIVATE_NETWORKS = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),   # link-local
    ipaddress.ip_network("::1/128"),           # IPv6 loopback
    ipaddress.ip_network("fc00::/7"),          # IPv6 private
]


# ── URL validation (SSRF protection) ─────────────────────────────────────────
def _validate_url(url: str) -> tuple[bool, str | None]:
    """
    Validate URL before any network call.
    Returns (ok, reason_if_not_ok).

    Checks:
      • Scheme must be http or https
      • Hostname must not resolve to a private/loopback IP
    """
    try:
        parsed = urlparse(url)
    except Exception:
        return False, "unparseable URL"

    # Scheme check
    if parsed.scheme not in ("http", "https"):
        return False, f"rejected scheme '{parsed.scheme}' — only http/https allowed"

    # Hostname check
    hostname = parsed.hostname
    if not hostname:
        return False, "no hostname in URL"

    # Resolve hostname and check against private ranges
    try:
        addr_infos = socket.getaddrinfo(hostname, None)
        for addr_info in addr_infos:
            ip_str = addr_info[4][0]
            try:
                ip = ipaddress.ip_address(ip_str)
                for private_net in _PRIVATE_NETWORKS:
                    if ip in private_net:
                        return False, f"SSRF blocked — {hostname} resolves to private IP {ip_str}"
            except ValueError:
                continue
    except socket.gaierror:
        # DNS resolution failed — let the download attempt handle this naturally
        # Don't block here, the actual request will fail with a clearer error
        pass

    return True, None


# ── Login wall detection ──────────────────────────────────────────────────────
def _is_login_wall_redirect(response: requests.Response) -> tuple[bool, str]:
    """
    Check if a response is a login wall based on redirect URL.
    Returns (is_wall, reason).
    """
    final_url = response.url.lower()
    for indicator in _LOGIN_PATH_INDICATORS:
        if indicator in final_url:
            return True, f"redirected to login page: {response.url[:100]}"
    return False, ""


def _is_login_wall_content(first_bytes: bytes, expected_ext: str) -> tuple[bool, str]:
    """
    Verify file content matches expected format by checking magic bytes.
    Returns (is_wall_or_mismatch, reason).

    If the file starts with HTML indicators → login wall.
    If magic bytes don't match expected format → content mismatch.
    """
    if not first_bytes:
        return False, ""

    # Check for HTML content (login wall / error page)
    fb_lower = first_bytes[:20].lower()
    for indicator in _HTML_INDICATORS:
        if fb_lower.startswith(indicator.lower()):
            return True, "server returned HTML page instead of file (login wall or error page)"

    # Check magic bytes match expected format
    expected_magic = _MAGIC_BYTES.get(expected_ext, [])
    if expected_magic:
        if not any(first_bytes.startswith(magic) for magic in expected_magic):
            # Special case: docx and xlsx both use PK zip format, xls and doc use OLE2
            # so if ext is .docx but bytes match .xlsx that's fine — same zip container
            zip_exts = {".docx", ".xlsx"}
            ole_exts = {".doc", ".xls"}
            actual_is_zip = first_bytes.startswith(b"PK\x03\x04")
            actual_is_ole = first_bytes.startswith(b"\xd0\xcf\x11\xe0")

            if expected_ext in zip_exts and actual_is_zip:
                pass   # cross-compatible zip formats — allow
            elif expected_ext in ole_exts and actual_is_ole:
                pass   # cross-compatible OLE2 formats — allow
            else:
                hex_preview = first_bytes[:8].hex()
                return True, f"content mismatch — expected {expected_ext}, got bytes: {hex_preview}"

    return False, ""


# ── Pre-flight DB check ────────────────────────────────────────────────────────
def _load_stored_urls() -> set[str]:
    try:
        conn = pyodbc.connect(
            f"DRIVER={{{config.MSSQL_DRIVER}}};"
            f"SERVER={config.MSSQL_SERVER};"
            f"DATABASE={config.MSSQL_DATABASE};"
            f"UID={config.MSSQL_USERNAME};"
            f"PWD={config.MSSQL_PASSWORD};"
            "TrustServerCertificate=yes;",
            timeout=5,
        )
        cursor = conn.cursor()
        cursor.execute(
            "SELECT source_url FROM financial_statements WHERE status = 'stored'"
        )
        urls = {row[0] for row in cursor.fetchall()}
        conn.close()
        print(f"  [download] pre-flight: {len(urls)} URLs already stored in DB")
        return urls
    except Exception as exc:
        print(f"  [download] pre-flight DB check skipped ({exc})")
        return set()


# ── Helpers ───────────────────────────────────────────────────────────────────
def _safe(text: str, max_len: int = 80) -> str:
    text = re.sub(r'[\\/*?:"<>|]', "_", text)
    text = re.sub(r'\s+', "_", text.strip())
    return text[:max_len]


def _detect_ext(url: str, content_type: str) -> str | None:
    suffix = Path(urlparse(url).path).suffix.lower()
    if suffix in config.SUPPORTED_EXTENSIONS:
        return suffix
    ct = (content_type or "").lower()
    for ext, mime in config.SUPPORTED_EXTENSIONS.items():
        if mime in ct:
            return ext
    return None


def _dest_path(sector: str, company: str, year: str, filename: str) -> Path:
    folder = (
        Path(config.DOWNLOAD_DIR)
        / _safe(sector)
        / _safe(company)
        / _safe(year)
    )
    folder.mkdir(parents=True, exist_ok=True)
    return folder / filename


def _is_psx(url: str) -> bool:
    return any(d in url for d in _PSX_DOMAINS)


def _make_session(url: str) -> requests.Session:
    session = requests.Session()
    session.headers.update(_HEADERS)
    if _is_psx(url):
        try:
            session.get(_PSX_PORTAL, timeout=15)
            session.headers["Referer"] = _PSX_PORTAL
        except Exception:
            pass
    else:
        parsed = urlparse(url)
        session.headers["Referer"] = f"{parsed.scheme}://{parsed.netloc}/"
    return session


def _stream_download(
    url: str, dest: Path, ext: str
) -> tuple[bool, str | None, str | None]:
    """
    Download url to dest with retries.
    Returns (ok, error_or_None, wall_reason_or_None).

    PSX URLs:
      - Acquire _psx_semaphore before any attempt (max PSX_MAX_CONCURRENT at once)
      - Use _PSX_MAX_RETRY retries with _PSX_BACKOFF base + random jitter
      - IncompleteRead and ConnectionReset are retried with longer waits
    Non-PSX URLs:
      - Standard _MAX_RETRY retries with _BACKOFF base

    Login wall detection happens immediately on first response —
    no retries wasted if a wall is detected.
    """
    import random

    is_psx      = _is_psx(url)
    max_retry   = _PSX_MAX_RETRY if is_psx else _MAX_RETRY
    backoff     = _PSX_BACKOFF   if is_psx else _BACKOFF
    last_error  = None
    wall_reason = None

    # Acquire PSX semaphore before starting — limits concurrent PSX downloads
    sem = _psx_semaphore if is_psx else None
    if sem:
        sem.acquire()

    try:
        for attempt in range(max_retry):
            try:
                session = _make_session(url)
                resp    = session.get(url, stream=True, timeout=_TIMEOUT,
                                      allow_redirects=True)
                resp.raise_for_status()

                # ── Login wall: redirect URL check ────────────────────────
                is_wall, reason = _is_login_wall_redirect(resp)
                if is_wall:
                    return False, reason, reason

                # ── Read first chunk for content verification ─────────────
                first_chunk = b""
                chunks      = []
                for chunk in resp.iter_content(chunk_size=8192):
                    if chunk:
                        if not first_chunk:
                            first_chunk = chunk
                            # ── Login wall: content check ──────────────────
                            is_wall, reason = _is_login_wall_content(first_chunk, ext)
                            if is_wall:
                                wall_reason = reason
                                return False, reason, wall_reason
                        chunks.append(chunk)

                # Write to disk
                with open(dest, "wb") as fh:
                    for chunk in chunks:
                        fh.write(chunk)

                return True, None, None

            except requests.exceptions.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else 0
                if status in (401, 403):
                    reason = f"HTTP {status} — authentication required (login wall)"
                    return False, reason, reason   # no retry on auth errors
                if status == 502 and is_psx:
                    last_error = f"502 Proxy Error (PSX overloaded) attempt {attempt+1}/{max_retry}"
                else:
                    last_error = str(exc)

            except Exception as exc:
                last_error = str(exc)
                # IncompleteRead / ConnectionReset — always worth retrying
                err_str = str(exc).lower()
                if any(k in err_str for k in ("incompleteread", "connectionreset", "connection aborted")):
                    last_error = f"connection interrupted attempt {attempt+1}/{max_retry}: {str(exc)[:80]}"

            if attempt < max_retry - 1:
                wait = backoff * (2 ** attempt)
                if is_psx:
                    wait += random.uniform(0, _PSX_JITTER)
                print(f"    [retry {attempt+2}/{max_retry}] {url[:60]} (wait {wait:.1f}s)")
                time.sleep(wait)

        return False, last_error, None

    finally:
        if sem:
            sem.release()


def _md5(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


# ── Per-file worker ───────────────────────────────────────────────────────────
def _process_one(
    r:           dict,
    sector:      str,
    stored_urls: set[str],
    seen_hashes: dict[str, str],
    hash_lock:   threading.Lock,
) -> dict:
    """Download (or skip) a single URL. Returns enriched record."""
    url     = r.get("url", "")
    company = r.get("extracted_company", "Unknown")
    year    = r.get("extracted_year",    "unknown")
    title   = r.get("title",             "document")

    record: dict = dict(r)
    record.update({
        "download_ok":  False,
        "local_path":   None,
        "file_ext":     None,
        "content_hash": None,
        "duplicate_of": None,
        "skipped_db":   False,
        "login_wall":   False,
    })

    if not url:
        record["error"] = "no URL"
        return record

    # ── Step 0: URL validation ────────────────────────────────────────────
    url_ok, url_reason = _validate_url(url)
    if not url_ok:
        print(f"    [REJECT] {url_reason} — {url[:70]}")
        record["error"] = url_reason
        return record

    # ── Step 1: Pre-flight DB check ───────────────────────────────────────
    if url in stored_urls:
        print(f"    [db-skip] {url[:80]}")
        record["skipped_db"]  = True
        record["download_ok"] = True
        return record

    # ── Step 2: HEAD request ──────────────────────────────────────────────
    content_type  = ""
    content_length = None
    try:
        session  = _make_session(url)
        head     = session.head(url, timeout=15, allow_redirects=True)
        content_type   = head.headers.get("Content-Type", "")
        content_length = head.headers.get("Content-Length")

        # Login wall check on HEAD redirect
        is_wall, reason = _is_login_wall_redirect(head)
        if is_wall:
            print(f"    [WALL]  {reason[:80]}")
            record["error"]      = reason
            record["login_wall"] = True
            return record

        # File size warning
        if content_length:
            size_bytes = int(content_length)
            if size_bytes > _MAX_SIZE_BYTES:
                size_mb = size_bytes / (1024 * 1024)
                print(f"    [WARN]  Large file {size_mb:.0f}MB — {url[:60]}")
                record["size_warning"] = f"{size_mb:.0f}MB exceeds {_MAX_SIZE_BYTES // (1024*1024)}MB threshold"

    except Exception:
        pass   # HEAD failed — try GET anyway, some servers don't support HEAD

    # ── Step 3: Extension check ───────────────────────────────────────────
    ext = _detect_ext(url, content_type)
    if ext is None:
        record["error"] = f"unsupported type (CT={content_type[:60]})"
        return record

    # ── Step 4: Build dest path ───────────────────────────────────────────
    url_hash = hashlib.md5(url.encode()).hexdigest()[:8]
    filename = f"{_safe(title, 60)}_{year}_{url_hash}{ext}"
    dest     = _dest_path(sector, company, year, filename)
    record["filename"] = filename

    # ── Step 5: URL idempotency (file already on disk) ────────────────────
    if dest.exists():
        existing_hash = _md5(dest)
        with hash_lock:
            if existing_hash in seen_hashes:
                print(f"    [dup]   {dest.name}")
                record["duplicate_of"] = seen_hashes[existing_hash]
                record["content_hash"] = existing_hash
                return record
            seen_hashes[existing_hash] = url
        print(f"    [skip]  {dest.name}")
        record.update({"download_ok": True, "local_path": str(dest),
                        "file_ext": ext, "content_hash": existing_hash})
        return record

    # ── Step 6: Download ──────────────────────────────────────────────────
    ok, err_msg, wall_reason = _stream_download(url, dest, ext)

    if not ok:
        if wall_reason:
            print(f"    [WALL]  {wall_reason[:80]} — {url[:60]}")
            record["error"]      = wall_reason
            record["login_wall"] = True
        else:
            print(f"    [FAIL]  {(err_msg or 'unknown')[:60]} — {url[:60]}")
            record["error"] = err_msg or "download failed"
        if dest.exists():
            dest.unlink()
        return record

    # ── Step 7: Content hash dedup ────────────────────────────────────────
    file_hash  = _md5(dest)
    file_size  = dest.stat().st_size
    size_kb    = round(file_size / 1024, 1)

    with hash_lock:
        if file_hash in seen_hashes:
            original_url = seen_hashes[file_hash]
            print(f"    [dup]   {dest.name}  (matches {original_url[:55]})")
            dest.unlink()
            record["duplicate_of"] = original_url
            record["content_hash"] = file_hash
            return record
        seen_hashes[file_hash] = url

    print(f"    [OK]    {ext[1:].upper():<5}  {size_kb}KB  {dest.name}")
    record.update({
        "download_ok":   True,
        "local_path":    str(dest),
        "file_ext":      ext,
        "content_hash":  file_hash,
        "file_size_kb":  size_kb,
    })
    return record


# ── Node ──────────────────────────────────────────────────────────────────────
def download_node(state: AgentState) -> AgentState:
    """
    Download all filtered results concurrently (DOWNLOAD_WORKERS at a time).
    Thread-safe dedup via hash_lock.
    """
    filtered = state["filtered_results"]
    sector   = state["sector"]
    errors   = list(state.get("errors", []))
    log      = state.get("log")

    stored_urls: set[str]       = _load_stored_urls()
    seen_hashes: dict[str, str] = {}
    hash_lock                   = threading.Lock()

    print(f"  [download] {len(filtered)} docs — {DOWNLOAD_WORKERS} concurrent workers")

    results_map: dict[int, dict] = {}

    with ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as executor:
        futures = {
            executor.submit(
                _process_one, r, sector, stored_urls, seen_hashes, hash_lock
            ): i
            for i, r in enumerate(filtered)
        }
        for future in as_completed(futures):
            idx = futures[future]
            try:
                results_map[idx] = future.result()
            except Exception as exc:
                results_map[idx] = {**filtered[idx], "download_ok": False,
                                    "error": str(exc)}
                errors.append(f"download worker error: {exc}")

    downloaded = [results_map[i] for i in range(len(filtered))]

    ok_count    = sum(1 for r in downloaded if r.get("download_ok") and not r.get("skipped_db") and not r.get("duplicate_of"))
    dup_count   = sum(1 for r in downloaded if r.get("duplicate_of"))
    skip_count  = sum(1 for r in downloaded if r.get("skipped_db"))
    fail_count  = sum(1 for r in downloaded if not r.get("download_ok") and not r.get("skipped_db") and not r.get("login_wall"))
    wall_count  = sum(1 for r in downloaded if r.get("login_wall"))

    # ── Per-document logging ──────────────────────────────────────────────
    if log:
        for r in downloaded:
            rec_log = {
                "company":      r.get("extracted_company", ""),
                "year":         r.get("extracted_year", ""),
                "doc_type":     r.get("doc_type", ""),
                "source_url":   r.get("url", ""),
                "filename":     r.get("filename", ""),
                "content_hash": r.get("content_hash", ""),
            }
            if r.get("skipped_db"):
                log.info("download", "db_preflight_skip",
                         "Already stored in DB — download skipped", rec=rec_log)
            elif r.get("login_wall"):
                log.warn("download", "login_wall",
                         f"⚠ LOGIN WALL — requires human review: {r.get('error', '')}",
                         rec=rec_log,
                         extra={"url": r.get("url"), "action_required": "manual download or auth setup"})
            elif r.get("duplicate_of"):
                log.info("download", "content_duplicate",
                         f"Duplicate of {r['duplicate_of'][:80]}", rec=rec_log)
            elif r.get("download_ok"):
                log.info("download", "download_ok",
                         f"Downloaded {(r.get('file_ext') or '').upper()} "
                         f"({r.get('file_size_kb', '?')}KB) — {r.get('filename', '')}",
                         rec=rec_log,
                         extra={"size_warning": r.get("size_warning")})
            else:
                log.error("download", "download_failed",
                          r.get("error", "unknown download error"), rec=rec_log)
        log.flush()

    print(f"  [download] {ok_count} saved  |  {dup_count} dups  |  "
          f"{skip_count} db-skipped  |  {fail_count} failed  |  {wall_count} login-walls")
    return {**state, "downloaded": downloaded, "errors": errors}