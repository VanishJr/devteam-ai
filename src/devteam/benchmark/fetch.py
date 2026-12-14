"""Download MBPP (sanitized) and MBPP+ at pinned revisions into the raw data folder.

`devteam data fetch` calls `main`. Every file comes from a URL that names a fixed commit,
and its size and SHA-256 checksum are compared with the values recorded below before
anything is saved. A file that is already present with the right checksum is not
downloaded again.

The raw folder holds hidden tests and reference solutions. By default it is `data/raw/`,
inside the gitignored `data/` folder, and nothing downloaded is ever committed (AGENTS.md
rules 1 and 2). Only the data and scoring commands read it: run-time code has no setting
for it. The command refuses a raw folder that git could commit or that lies inside the
public data folder, which run-time code reads.

Requirements (docs/requirements.md): D1, D3.
"""

import contextlib
import hashlib
import http.client
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from devteam.config import REPO_ROOT, Settings

DOWNLOAD_TIMEOUT_S = 60  # per network operation, not for the whole download
CHUNK_BYTES = 64 * 1024


@dataclass(frozen=True)
class RawFile:
    """One dataset file: where it comes from and what its bytes must be."""

    name: str  # file name inside the raw folder
    url: str  # download address that names a fixed commit
    size: int  # number of bytes
    sha256: str  # hex digest of the exact bytes


# MBPP, hand-verified ("sanitized") subset: 427 tasks. Proposal, section 5.
MBPP_SANITIZED = RawFile(
    name="sanitized-mbpp.json",
    url=(
        "https://raw.githubusercontent.com/google-research/google-research/"
        "f82046ba5aabbbb427dbfd38a254d26bff08b533/mbpp/sanitized-mbpp.json"
    ),
    size=255_053,
    sha256="ca95deaa9a01ef0a6f439f88bcf0dd3db3563d22f22aad6cae04ebb9a8d8c8e9",
)

# MBPP+ from EvalPlus: 378 tasks with the original asserts and the MBPP+ test script.
MBPP_PLUS = RawFile(
    name="mbppplus.parquet",
    url=(
        "https://huggingface.co/datasets/evalplus/mbppplus/resolve/"
        "b2d74c91837c3f2a20c1299ae98133cbe7cfa077/"
        "data/test-00000-of-00001-d5781c9c51e02795.parquet"
    ),
    size=1_129_135,
    sha256="dc20030b3788fccf617444edcb34138ef13d7e4fafd17bfcb8c1279dbb12399b",
)

RAW_FILES = (MBPP_SANITIZED, MBPP_PLUS)

# A download function: (url, largest number of bytes to read) -> the bytes read.
Download = Callable[[str, int], bytes]


class FetchError(Exception):
    """A download failed or did not match its checksum. The message is written for people."""


class RawDataSettings(BaseSettings):
    """The raw data folder, from `DEVTEAM_RAW_DATA_DIR`; by default `data/raw`.

    Read only by the data commands. A relative path starts at the repository root.
    """

    model_config = SettingsConfigDict(
        env_prefix="DEVTEAM_",
        env_file=REPO_ROOT / ".env",
        env_ignore_empty=True,
        extra="ignore",
        frozen=True,
    )

    raw_data_dir: Path = Path("data/raw")

    @field_validator("raw_data_dir")
    @classmethod
    def resolve_from_repo_root(cls, path: Path) -> Path:
        """Make a relative path absolute from the repository root, not the current folder."""
        return path if path.is_absolute() else REPO_ROOT / path


@dataclass(frozen=True)
class FetchResult:
    """What happened to one file."""

    file: RawFile
    path: Path
    downloaded: bool  # False if the file was already present with the right checksum


def sha256_hex(data: bytes) -> str:
    """Return the SHA-256 checksum of `data` as 64 hex characters."""
    return hashlib.sha256(data).hexdigest()


def check_outside_git(raw_dir: Path) -> None:
    """Refuse a raw folder inside the repository that is not under the gitignored `data/`."""
    folder = raw_dir.resolve()
    root = REPO_ROOT.resolve()
    if folder.is_relative_to(root) and not folder.is_relative_to(root / "data"):
        raise FetchError(
            f"the raw data folder {folder} is inside the repository but not under data/, so "
            "git could commit the downloaded files. Set DEVTEAM_RAW_DATA_DIR to a folder under "
            "data/ (the default is data/raw) or outside the repository."
        )


def check_apart_from_public(raw_dir: Path, public_dir: Path) -> None:
    """Refuse a raw folder that is the public data folder or lies inside it."""
    folder = raw_dir.resolve()
    public = public_dir.resolve()
    if folder.is_relative_to(public):
        raise FetchError(
            f"the raw data folder {folder} lies inside the public data folder {public}, which "
            "run-time code reads, so hidden tests would reach the agents. Set "
            "DEVTEAM_RAW_DATA_DIR to a separate folder (the default is data/raw)."
        )


def download_url(url: str, max_bytes: int) -> bytes:
    """Return at most `max_bytes` bytes from `url`. Every network problem becomes FetchError."""
    request = urllib.request.Request(url, headers={"User-Agent": "devteam-ai data fetch"})
    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_S) as response:
            chunks: list[bytes] = []
            remaining = max_bytes
            while remaining > 0:
                chunk = response.read(min(remaining, CHUNK_BYTES))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            return b"".join(chunks)
    except urllib.error.HTTPError as error:  # before URLError: it is a subclass of it
        raise FetchError(f"{url} answered HTTP {error.code} {error.reason}") from None
    # No network, DNS, timeout, reset (OSError); a cut or malformed response (HTTPException);
    # a malformed proxy or redirect address (ValueError, UnicodeError among them).
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as error:
        reason = error.reason if isinstance(error, urllib.error.URLError) else error
        raise FetchError(
            f"could not download {url}: {reason}. Check the internet connection (and the "
            "proxy, if you use one), then run the command again."
        ) from None


def check_content(file: RawFile, data: bytes) -> None:
    """Fail unless `data` has exactly the recorded size and checksum of `file`."""
    if len(data) == file.size and sha256_hex(data) == file.sha256:
        return
    # Only size + 1 bytes are read, so the checksum of a longer file is unknown.
    if len(data) > file.size:
        got = f"more than {file.size} bytes"
    else:
        got = f"{len(data)} bytes with SHA-256 {sha256_hex(data)}"
    raise FetchError(
        f"{file.name}: checksum mismatch, this file was not saved. Expected {file.size} bytes "
        f"with SHA-256 {file.sha256}, got {got}. "
        "The download was damaged or the source changed. Run the command again; if it "
        "fails the same way, tell the data lead instead of changing the pinned values."
    )


def fetch_one(raw_dir: Path, file: RawFile, download: Download) -> FetchResult:
    """Make sure `file` is in `raw_dir` with the right checksum, downloading it if needed."""
    path = raw_dir / file.name
    try:
        present = path.is_file() and sha256_hex(path.read_bytes()) == file.sha256
    except OSError as error:
        raise FetchError(f"could not read {path}: {error}") from None
    if present:
        return FetchResult(file=file, path=path, downloaded=False)

    # One byte more than expected, so that a longer file is caught as a mismatch.
    data = download(file.url, file.size + 1)
    check_content(file, data)

    # Write next to the target and rename: a cut-off write never leaves a half file
    # under the real name. A failed write or rename removes the partial file.
    partial = path.with_name(path.name + ".part")
    try:
        partial.write_bytes(data)
        partial.replace(path)
    except OSError as error:
        with contextlib.suppress(OSError):
            partial.unlink(missing_ok=True)
        raise FetchError(f"could not write {path}: {error}") from None
    return FetchResult(file=file, path=path, downloaded=True)


def prepare_raw_dir(raw_dir: Path, public_dir: Path) -> None:
    """Check that `raw_dir` stays out of git and out of `public_dir`, then create it."""
    check_outside_git(raw_dir)
    check_apart_from_public(raw_dir, public_dir)
    try:
        raw_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise FetchError(f"could not create the raw data folder {raw_dir}: {error}") from None


def ignore_result(result: FetchResult) -> None:
    """The default for `fetch_all(on_result=...)`: do nothing."""


def fetch_all(
    raw_dir: Path,
    public_dir: Path,
    files: Sequence[RawFile] = RAW_FILES,
    download: Download = download_url,
    on_result: Callable[[FetchResult], None] = ignore_result,
) -> list[FetchResult]:
    """Fetch every file into `raw_dir`, in order. Stops at the first error.

    `on_result` is called as soon as each file is done, so the command can report a file
    before a later one fails.
    """
    prepare_raw_dir(raw_dir, public_dir)
    results = []
    for file in files:
        result = fetch_one(raw_dir, file, download)
        on_result(result)
        results.append(result)
    return results


def print_result(result: FetchResult) -> None:
    """Print one line for a file that is in place with the right checksum."""
    status = "downloaded" if result.downloaded else "already present"
    print(f"  {result.file.name}: {status}, checksum ok", flush=True)


def main(files: Sequence[RawFile] = RAW_FILES, download: Download = download_url) -> int:
    """Run `devteam data fetch`: print one line per file and return the exit code.

    The parameters exist for tests; the command uses the defaults.
    """
    try:
        raw_dir = RawDataSettings().raw_data_dir
        public_dir = Settings().public_data_dir
    # ValidationError (an invalid value) is a ValueError, as is a .env that is not UTF-8;
    # OSError: a .env that cannot be read.
    except (ValueError, OSError) as error:
        print(
            f"devteam data fetch: error: could not read the settings from .env or the "
            f"environment: {error}",
            file=sys.stderr,
        )
        return 1
    print(f"Fetching MBPP-sanitized and MBPP+ into {raw_dir}", flush=True)
    try:
        fetch_all(raw_dir, public_dir, files, download, on_result=print_result)
    except FetchError as error:
        print(f"devteam data fetch: error: {error}", file=sys.stderr)
        return 1
    print("Done. The raw data holds hidden tests: never commit it or paste it anywhere.")
    return 0
