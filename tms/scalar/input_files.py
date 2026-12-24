"""For downloading a taskforce's HTTP input files onto the AP.

By default, HTCondor workers fetch any URL in 'transfer_input_files' themselves. That
fails for hosts that workers cannot reach (ex: behind a firewall). So, files on hosts in
'TMS_INPUT_DOWNLOAD_HOSTS' are downloaded here, once per taskforce, and are then given
to HTCondor as ordinary local files.

URLs may be pre-signed (the query string is a credential), so never log or raise a raw
URL -- use '_redact()'. This includes the text of 'requests' exceptions.
"""

import logging
import os
import re
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests  # type: ignore[import-untyped]
import urllib3

from ..config import ENV
from ..utils import TaskforceDirLogic

LOGGER = logging.getLogger(__name__)

_MAX_ATTEMPTS = 3
_RETRY_WAIT = 2  # seconds; multiplied by the attempt number
_MAX_REDIRECTS = 5
_SOCKET_TIMEOUT = 30  # seconds; max time without receiving any data
_CHUNK_SIZE = 64 * 1024

_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_TRANSIENT_STATUSES = {408, 429, 500, 502, 503, 504}

# Names end up in the submit description, where commas, quotes, '$', etc. are special
_SAFE_FILENAME = re.compile(r"[\w.~%+=@:()-]+")


class InputFileError(Exception):
    """Raise when an input file cannot be made available to the taskforce."""


class _TransientError(Exception):
    """Raise when a download failed but could succeed if retried."""


def _is_http(input_file: str) -> bool:
    return input_file.lower().startswith(("http://", "https://"))


def _redact(url: str) -> str:
    """Remove the parts of the URL that can hold secrets (userinfo, query, fragment)."""
    try:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.hostname}{parts.path}"
    except ValueError:
        return "<malformed url>"


def _is_downloadable(url: str) -> bool:
    """Return whether the URL is HTTP(S) and on an allowlisted host."""
    if not _is_http(url):
        return False
    # URL parsers disagree about these characters, which could disguise the real host
    if re.search(r"[\\\s\x00-\x1f]", url):
        raise InputFileError(f"input file URL has illegal characters: {_redact(url)}")
    try:
        host = urlsplit(url).hostname  # lowercased
    except ValueError:
        raise InputFileError("input file URL is malformed") from None
    return host in {h.lower() for h in ENV.TMS_INPUT_DOWNLOAD_HOSTS}


def _sandbox_name(input_file: str) -> str:
    """Return the name the file will have in the job's (flat) sandbox.

    For URLs, HTCondor also ignores the query string when naming the file.
    """
    try:
        path = urlsplit(input_file).path if "://" in input_file else input_file
    except ValueError:
        raise InputFileError("input file URL is malformed") from None
    return path.rsplit("/", maxsplit=1)[-1]


def get_sandbox_names(input_files: list[str]) -> list[str]:
    """Return the names to give the pilot, so it can share the files with containers.

    Directories are invalid. The envfile is excluded, since it holds secrets that
    containers should not see.
    """
    names = []
    for input_file in input_files:
        name = _sandbox_name(input_file)
        is_url = "://" in input_file
        # NOTE: 'isdir()' is false for any path that the TMS's container can't see
        if name in ("", ".", "..") or (not is_url and os.path.isdir(input_file)):
            raise InputFileError(
                "input file is a directory or has no file name: "
                f"{_redact(input_file) if is_url else input_file}"
            )
        if name != TaskforceDirLogic.envfile_name and name not in names:
            names.append(name)
    return names


def _open_url(session: requests.Session, url: str) -> requests.Response:
    """GET the URL, only following redirects that stay on allowlisted hosts."""
    for _ in range(_MAX_REDIRECTS + 1):
        resp = session.get(
            url,
            stream=True,
            timeout=_SOCKET_TIMEOUT,
            allow_redirects=False,  # each hop needs to be checked
            headers={"Accept-Encoding": "identity"},
            # no-op: stops 'requests' adding credentials from ~/.netrc, since a second
            #   auth method can invalidate a pre-signed URL
            auth=lambda r: r,
        )
        if resp.status_code not in _REDIRECT_STATUSES:
            return resp
        resp.close()
        url = urljoin(url, resp.headers.get("Location", ""))
        if not _is_downloadable(url):
            raise InputFileError(f"redirected to a disallowed host: {_redact(url)}")
    raise InputFileError("too many redirects")


def _attempt_download(
    session: requests.Session, url: str, tmp: Path, deadline: float
) -> None:
    """Download the URL to `tmp`."""
    max_bytes = ENV.TMS_INPUT_DOWNLOAD_MAX_BYTES

    with _open_url(session, url) as resp:
        if resp.status_code in _TRANSIENT_STATUSES:
            raise _TransientError(f"HTTP status {resp.status_code}")
        if resp.status_code != 200:
            raise InputFileError(f"HTTP status {resp.status_code}")

        length = resp.headers.get("Content-Length", "")
        expected = int(length) if length.isdecimal() else None
        if expected is not None and expected > max_bytes:
            raise InputFileError(f"file is larger than {max_bytes} bytes")

        n_bytes = 0
        with open(tmp, "wb") as f:
            # use 'raw' to save the exact bytes, ex: don't gunzip a '.gz' file
            for chunk in resp.raw.stream(_CHUNK_SIZE, decode_content=False):
                n_bytes += len(chunk)
                if n_bytes > max_bytes:
                    raise InputFileError(f"file is larger than {max_bytes} bytes")
                if time.monotonic() > deadline:
                    raise InputFileError("download timed out")
                f.write(chunk)

        if expected is not None and n_bytes != expected:
            raise _TransientError(f"got {n_bytes} of {expected} bytes")


def _download(session: requests.Session, url: str, dest: Path) -> None:
    """Download the URL to `dest`, retrying transient failures."""
    deadline = time.monotonic() + ENV.TMS_INPUT_DOWNLOAD_TIMEOUT
    tmp = dest.with_name(f".{dest.name}.part")

    try:
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                _attempt_download(session, url, tmp, deadline)
                os.replace(tmp, dest)  # atomic, so `dest` is never a partial file
                return
            except _TransientError as e:
                reason = str(e)
            except (
                requests.ConnectionError,
                requests.Timeout,
                urllib3.exceptions.HTTPError,  # raised while streaming the body
            ) as e:
                reason = type(e).__name__  # NOTE: str(e) can include the raw URL

            wait = _RETRY_WAIT * attempt
            if attempt == _MAX_ATTEMPTS or time.monotonic() + wait > deadline:
                raise InputFileError(f"{reason} (after {attempt} attempts)")
            LOGGER.warning(f"Retrying download of {_redact(url)} -- {reason}")
            time.sleep(wait)
    except InputFileError as e:
        raise InputFileError(
            f"failed to download input file {_redact(url)}: {e}"
        ) from None
    except (requests.RequestException, OSError) as e:  # ex: invalid URL, disk is full
        raise InputFileError(
            f"failed to download input file {_redact(url)}: {type(e).__name__}"
        ) from None
    finally:
        tmp.unlink(missing_ok=True)


def localize_input_files(taskforce_uuid: str, input_files: list[str]) -> list[str]:
    """Download the files on allowlisted hosts, and return the list with local paths.

    All other entries (local paths, other URLs) are returned as is. Order is preserved.

    NOTE: this blocks, so call it in a thread.
    """
    to_download = [f for f in input_files if _is_downloadable(f)]
    if not to_download:
        return list(input_files)

    # Check every name before downloading anything
    all_names = [TaskforceDirLogic.envfile_name, *map(_sandbox_name, input_files)]
    for url in to_download:
        name = _sandbox_name(url)
        if name in (".", "..") or not _SAFE_FILENAME.fullmatch(name):
            raise InputFileError(f"input file URL has no usable name: {_redact(url)}")
        if all_names.count(name) > 1:
            raise InputFileError(f"multiple input files are named '{name}'")

    inputs_dir = TaskforceDirLogic.create(taskforce_uuid) / "inputs"
    inputs_dir.mkdir(exist_ok=True)

    localized = []
    with requests.Session() as session:
        for input_file in input_files:
            if input_file in to_download:
                dest = inputs_dir / _sandbox_name(input_file)
                LOGGER.info(f"Downloading {_redact(input_file)} to {dest}")
                _download(session, input_file, dest)
                localized.append(str(dest))
            else:
                localized.append(input_file)
    return localized
