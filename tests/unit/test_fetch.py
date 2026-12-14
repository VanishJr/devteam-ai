"""B-04: `devteam data fetch` downloads pinned files, checks them and keeps them out of git.

No test touches the network. Downloads are replaced by a fake that serves made-up bytes,
and the real download function is tested against a patched `urlopen`.
"""

import hashlib
import io
import re
import shutil
import subprocess
import urllib.error
import urllib.request

import pytest

from devteam import cli
from devteam.benchmark import fetch
from devteam.config import REPO_ROOT


def made_up_file(name: str, content: bytes) -> fetch.RawFile:
    """A RawFile whose recorded size and checksum match `content`."""
    return fetch.RawFile(
        name=name,
        url=f"https://example.invalid/{name}",
        size=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
    )


CONTENT = {"tasks.json": b'[{"task_id": 1, "text": "made up"}]', "tests.parquet": b"PAR1 fake"}
FILES = tuple(made_up_file(name, content) for name, content in CONTENT.items())


class FakeDownload:
    """Serves bytes by URL and records which URLs were asked for."""

    def __init__(self, served: dict[str, bytes] | None = None) -> None:
        self.served = served or {file.url: CONTENT[file.name] for file in FILES}
        self.urls: list[str] = []

    def __call__(self, url: str, max_bytes: int) -> bytes:
        self.urls.append(url)
        return self.served[url][:max_bytes]


# --- Criterion: downloads MBPP-sanitized and MBPP+ at pinned revisions into the raw folder ---


def test_downloads_every_file_into_the_raw_folder(tmp_path) -> None:
    raw_dir = tmp_path / "raw"
    download = FakeDownload()

    results = fetch.fetch_all(raw_dir, FILES, download)

    assert download.urls == [file.url for file in FILES]
    assert [result.downloaded for result in results] == [True, True]
    for file in FILES:
        assert (raw_dir / file.name).read_bytes() == CONTENT[file.name]
    assert sorted(path.name for path in raw_dir.iterdir()) == sorted(CONTENT)


def test_every_source_is_pinned_to_a_commit() -> None:
    assert [file.name for file in fetch.RAW_FILES] == ["sanitized-mbpp.json", "mbppplus.parquet"]
    for file in fetch.RAW_FILES:
        assert file.url.startswith("https://")
        assert re.search(r"/[0-9a-f]{40}/", file.url), f"{file.name} is not pinned to a commit"
        assert "/main/" not in file.url and "/master/" not in file.url
        assert re.fullmatch(r"[0-9a-f]{64}", file.sha256)
        assert file.size > 0


def test_the_default_raw_folder_is_data_raw_in_the_repository(monkeypatch) -> None:
    monkeypatch.delenv("DEVTEAM_RAW_DATA_DIR", raising=False)

    settings = fetch.RawDataSettings(_env_file=None)

    assert settings.raw_data_dir == REPO_ROOT / "data" / "raw"


def test_a_relative_raw_folder_starts_at_the_repository_root(monkeypatch) -> None:
    monkeypatch.setenv("DEVTEAM_RAW_DATA_DIR", "data/elsewhere")

    assert fetch.RawDataSettings(_env_file=None).raw_data_dir == REPO_ROOT / "data" / "elsewhere"


# --- Criterion: a checksum mismatch stops the command with a clear error ---


@pytest.mark.parametrize(
    "served",
    [b"PAR1 fakE", b"PAR1 fake and more", b"PAR1"],
    ids=["changed byte", "longer", "shorter"],
)
def test_a_checksum_mismatch_stops_with_a_clear_error_and_saves_nothing(tmp_path, served) -> None:
    raw_dir = tmp_path / "raw"
    bad = FILES[1]
    download = FakeDownload({FILES[0].url: CONTENT[FILES[0].name], bad.url: served})

    with pytest.raises(fetch.FetchError) as error:
        fetch.fetch_all(raw_dir, FILES, download)

    message = str(error.value)
    assert bad.name in message
    assert "checksum mismatch" in message
    assert bad.sha256 in message
    assert not (raw_dir / bad.name).exists()
    assert not (raw_dir / f"{bad.name}.part").exists()


def test_the_download_asks_for_one_byte_more_than_expected(tmp_path) -> None:
    asked: list[int] = []

    def download(url: str, max_bytes: int) -> bytes:
        asked.append(max_bytes)
        return CONTENT[url.rsplit("/", 1)[1]]

    fetch.fetch_all(tmp_path / "raw", FILES, download)

    assert asked == [file.size + 1 for file in FILES]


# --- Criterion: running the command twice does not download again ---


def test_a_second_run_downloads_nothing(tmp_path) -> None:
    raw_dir = tmp_path / "raw"
    fetch.fetch_all(raw_dir, FILES, FakeDownload())
    second = FakeDownload()

    results = fetch.fetch_all(raw_dir, FILES, second)

    assert second.urls == []
    assert [result.downloaded for result in results] == [False, False]


def test_a_damaged_file_is_downloaded_again(tmp_path) -> None:
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    damaged = FILES[0]
    (raw_dir / damaged.name).write_bytes(b"cut off")
    download = FakeDownload()

    fetch.fetch_all(raw_dir, FILES, download)

    assert damaged.url in download.urls
    assert (raw_dir / damaged.name).read_bytes() == CONTENT[damaged.name]


# --- Criterion: without network access the command fails with a readable message ---


def no_network(*args, **kwargs):
    raise urllib.error.URLError("[Errno -3] Temporary failure in name resolution")


def test_without_network_the_command_prints_a_message_not_a_traceback(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("DEVTEAM_RAW_DATA_DIR", str(tmp_path / "raw"))
    monkeypatch.setattr(urllib.request, "urlopen", no_network)

    exit_code = cli.main(["data", "fetch"])

    error_output = capsys.readouterr().err
    assert exit_code == 1
    assert error_output.startswith("devteam data fetch: error: could not download https://")
    assert "Temporary failure in name resolution" in error_output
    assert "internet connection" in error_output
    assert "Traceback" not in error_output


@pytest.mark.parametrize(
    "problem",
    [
        urllib.error.URLError("[Errno 111] Connection refused"),
        TimeoutError("timed out"),
        ConnectionResetError("connection reset by peer"),
        urllib.error.HTTPError("https://example.invalid", 404, "Not Found", {}, None),
    ],
    ids=["no route", "timeout", "reset", "http 404"],
)
def test_download_url_turns_network_errors_into_fetch_error(monkeypatch, problem) -> None:
    def failing_urlopen(*args, **kwargs):
        raise problem

    monkeypatch.setattr(urllib.request, "urlopen", failing_urlopen)

    with pytest.raises(fetch.FetchError) as error:
        fetch.download_url("https://example.invalid/file", 10)

    assert "https://example.invalid" in str(error.value)


def test_download_url_reads_at_most_the_given_number_of_bytes(monkeypatch) -> None:
    def serving_urlopen(*args, **kwargs):
        return io.BytesIO(b"x" * 200_000)  # BytesIO is a context manager with read(n)

    monkeypatch.setattr(urllib.request, "urlopen", serving_urlopen)

    assert fetch.download_url("https://example.invalid/file", 100_001) == b"x" * 100_001


def test_the_command_prints_one_line_per_file(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("DEVTEAM_RAW_DATA_DIR", str(tmp_path / "raw"))

    exit_code = fetch.main(FILES, FakeDownload())

    output = capsys.readouterr().out
    assert exit_code == 0
    for file in FILES:
        assert f"{file.name}: downloaded, checksum ok" in output


# --- Criterion: `git status` shows no data files after the command ---


def test_raw_files_are_gitignored() -> None:
    if shutil.which("git") is None or not (REPO_ROOT / ".git").exists():
        pytest.skip("needs git and a git checkout")
    for file in fetch.RAW_FILES:
        path = f"data/raw/{file.name}"
        result = subprocess.run(  # noqa: S603 - our own command, not model-written code
            ["git", "check-ignore", "--quiet", path],
            cwd=REPO_ROOT,
            check=False,
        )
        assert result.returncode == 0, f"{path} is not gitignored"


def test_a_raw_folder_inside_the_repo_but_outside_data_is_refused() -> None:
    folder = REPO_ROOT / "not-ignored-raw"

    with pytest.raises(fetch.FetchError) as error:
        fetch.fetch_all(folder, FILES, FakeDownload())

    assert "not under data/" in str(error.value)
    assert not folder.exists()


@pytest.mark.parametrize("inside", ["data/raw", "data", "data/raw/nested"])
def test_a_raw_folder_under_data_is_accepted(inside) -> None:
    fetch.check_outside_git(REPO_ROOT / inside)


def test_a_raw_folder_outside_the_repository_is_accepted(tmp_path) -> None:
    fetch.check_outside_git(tmp_path / "raw")
