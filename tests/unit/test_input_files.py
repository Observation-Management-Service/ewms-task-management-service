"""Unit tests for downloading input files."""

import dataclasses as dc
import json
import logging
import shlex
import threading
import time
import uuid
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tms.config import ENV
from tms.scalar import input_files, scalar, starter
from tms.scalar.input_files import InputFileError, localize_input_files
from tms.utils import TaskforceDirLogic

BODY = b"\x1f\x8b not really gzip" * 10_000
SECRET = "X-Signature=s3cr3t"


class Handler(BaseHTTPRequestHandler):
    """Serve canned responses, chosen by the first path segment."""

    hits: Counter = Counter()

    def do_GET(self) -> None:
        """Handle GET."""
        Handler.hits[self.path] += 1
        port = self.headers["Host"].split(":")[1]
        kind = self.path.split("/")[1]

        if kind == "missing":
            self.send_error(404)
        elif kind == "down" or (kind == "flaky" and Handler.hits[self.path] == 1):
            self.send_error(503)
        elif kind in ("redirect-ok", "redirect-bad"):
            host = "127.0.0.1" if kind == "redirect-ok" else "localhost"
            self.send_response(302)
            self.send_header("Location", f"http://{host}:{port}/ok/other?{SECRET}")
            self.end_headers()
        elif kind == "loop":
            self.send_response(302)
            self.send_header("Location", self.path)
            self.end_headers()
        else:
            self.send_response(200)
            if kind == "gzip":
                self.send_header("Content-Encoding", "gzip")
            if kind == "truncated":
                self.send_header("Content-Length", str(len(BODY) + 5))
            elif kind != "no-length":
                self.send_header("Content-Length", str(len(BODY)))
            self.end_headers()
            if kind == "slow":
                self.wfile.write(BODY[: len(BODY) // 2])
                time.sleep(1.5)
                self.wfile.write(BODY[len(BODY) // 2 :])
            else:
                self.wfile.write(BODY)

    def log_message(self, *args: Any) -> None:
        """Silence."""


@pytest.fixture(scope="module")
def base() -> Iterator[str]:
    """Run a local server and yield its URL."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture(autouse=True)
def set_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Allow the test server, and return a function to change the config."""

    def _set(**kwargs: Any) -> None:
        monkeypatch.setattr(input_files, "ENV", dc.replace(input_files.ENV, **kwargs))

    Handler.hits.clear()
    monkeypatch.setattr(input_files, "_RETRY_WAIT", 0)
    _set(TMS_INPUT_DOWNLOAD_HOSTS=["127.0.0.1"])
    return _set


@pytest.fixture
def tf(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """Use a temporary parent dir, and return a taskforce uuid."""
    monkeypatch.setattr(TaskforceDirLogic, "parent", tmp_path)
    return uuid.uuid4().hex


def inputs_dir(tf: str) -> Any:
    """Get where downloads go."""
    return TaskforceDirLogic.create(tf) / "inputs"


def test_mixed(tf: str, base: str) -> None:
    """Only allowlisted URLs are replaced; order is kept."""
    others = ["foo", "bar/baz", "osdf:///x/y", "https://example.com/z?a=b", "dir/"]
    ret = localize_input_files(
        tf, [others[0], f"{base}/ok/a.gz?{SECRET}", *others[1:], f"{base}/ok/b"]
    )
    a, b = inputs_dir(tf) / "a.gz", inputs_dir(tf) / "b"
    assert ret == [others[0], str(a), *others[1:], str(b)]
    assert a.read_bytes() == b.read_bytes() == BODY
    assert sorted(inputs_dir(tf).iterdir()) == [a, b]  # no temp files
    assert Handler.hits[f"/ok/a.gz?{SECRET}"] == 1  # query was sent


@pytest.mark.parametrize("hosts", [[], ["example.com"], ["0.0.1"]])
def test_not_allowlisted(tf: str, base: str, set_env: Any, hosts: list) -> None:
    """Nothing is downloaded or rejected for hosts that aren't listed."""
    set_env(TMS_INPUT_DOWNLOAD_HOSTS=hosts)
    files = [f"{base}/ok/a", f"{base}/ok/a", "x/a"]
    assert localize_input_files(tf, files) == files
    assert not Handler.hits


def test_host_is_case_insensitive(set_env: Any) -> None:
    """Hostname case and port are ignored."""
    set_env(TMS_INPUT_DOWNLOAD_HOSTS=["Data.Example.com"])
    assert input_files._is_downloadable("HTTPS://DATA.example.COM:8443/f")
    assert not input_files._is_downloadable("https://data.example.com.evil.org/f")
    assert not input_files._is_downloadable("https://data.example.com@evil.org/f")


@pytest.mark.parametrize("kind", ["flaky", "gzip", "no-length", "redirect-ok"])
def test_success(tf: str, base: str, kind: str) -> None:
    """The exact bytes are saved, under the original URL's name."""
    assert localize_input_files(tf, [f"{base}/{kind}/f"]) == [str(inputs_dir(tf) / "f")]
    assert (inputs_dir(tf) / "f").read_bytes() == BODY


@pytest.mark.parametrize(
    "kind,match,n_hits",
    [
        ("missing", "404", 1),
        ("down", "503", 3),
        ("truncated", "after 3 attempts", 3),
        ("redirect-bad", "disallowed host", 1),
        ("loop", "too many redirects", 6),
    ],
)
def test_failure(
    tf: str, base: str, kind: str, match: str, n_hits: int, caplog: Any
) -> None:
    """Failures raise, leave no files, and don't reveal the signature."""
    caplog.set_level(logging.DEBUG, logger="tms")
    with pytest.raises(InputFileError, match=match) as exc:
        localize_input_files(tf, [f"{base}/{kind}/f?{SECRET}"])
    assert Handler.hits[f"/{kind}/f?{SECRET}"] == n_hits
    assert not list(inputs_dir(tf).iterdir())
    assert SECRET not in str(exc.value)
    assert not [r for r in caplog.records if r.name[:3] == "tms" and SECRET in r.getMessage()]


def test_cannot_connect(tf: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The 'requests' error text, which has the raw URL, isn't used."""
    monkeypatch.setattr(input_files, "_SOCKET_TIMEOUT", 0.2)
    with pytest.raises(InputFileError, match="Connect.*after 3 attempts") as exc:
        localize_input_files(tf, [f"http://127.0.0.1:1/f?{SECRET}"])
    assert SECRET not in str(exc.value)


@pytest.mark.parametrize("kind", ["ok", "no-length"])
def test_oversize(tf: str, base: str, set_env: Any, kind: str) -> None:
    """The limit applies whether or not the server gives a length."""
    set_env(TMS_INPUT_DOWNLOAD_MAX_BYTES=len(BODY) - 1)
    with pytest.raises(InputFileError, match="larger than"):
        localize_input_files(tf, [f"{base}/{kind}/f"])
    assert not list(inputs_dir(tf).iterdir())


def test_timeout(tf: str, base: str, set_env: Any) -> None:
    """The time limit covers the whole download."""
    set_env(TMS_INPUT_DOWNLOAD_TIMEOUT=1)
    with pytest.raises(InputFileError, match="timed out"):
        localize_input_files(tf, [f"{base}/slow/f"])


@pytest.mark.parametrize(
    "files",
    [
        ["{base}/ok/a", "{base}/no-length/a"],
        ["{base}/ok/a", "some/dir/a"],
        ["{base}/ok/a", "https://example.com/a?b=c"],
        ["{base}/ok/" + TaskforceDirLogic.envfile_name],
        ["{base}"],
        ["{base}/ok/"],
        ["{base}/ok/.."],
        ["{base}/ok/a,b"],
        ["{base}/ok/$(x)"],
        ["{base}\\@example.com/a"],
    ],
)
def test_bad_names(tf: str, base: str, files: list[str]) -> None:
    """Unusable or clashing names are rejected before downloading."""
    with pytest.raises(InputFileError):
        localize_input_files(tf, [f.replace("{base}", base) for f in files])
    assert not Handler.hits


########################################################################################
# telling the pilot


@pytest.mark.parametrize(
    "files,names",
    [
        ([], []),
        (["foo", "/bar/baz"], ["foo", "baz"]),
        (["https://example.com/a/b.json?x=1/2", "osdf:///x/y"], ["b.json", "y"]),
        (["a/same", "b/same"], ["same"]),
        (["foo", f"/x/{TaskforceDirLogic.envfile_name}"], ["foo"]),
    ],
)
def test_pilot_input_files(tf: str, files: list[str], names: list[str]) -> None:
    """The envfile lists the names as they'll be on the worker, whatever the user set."""
    taskforce = make_taskforce(tf, "")
    pilot_config = taskforce["pilot_config"]
    pilot_config["input_files"] = files
    pilot_config["environment"]["EWMS_PILOT_INPUT_FILES"] = '["user-value"]'

    starter.make_condor_job_description(
        tf, pilot_config, taskforce["worker_config"], n_workers=1
    )
    assert read_pilot_input_files(tf) == names


@pytest.mark.parametrize(
    "bad", ["some/dir/", "/", "..", "{tmp}", "http://example.com", "osdf:///a/b/?x=1"]
)
def test_directories_are_invalid(tmp_path: Any, bad: str) -> None:
    """Directories are rejected, whether or not they have a trailing slash."""
    with pytest.raises(InputFileError, match="directory") as exc:
        input_files.get_sandbox_names(["ok", bad.replace("{tmp}", str(tmp_path))])
    assert "x=1" not in str(exc.value)


def test_malformed_url() -> None:
    """A URL that can't be parsed is reported, instead of crashing the TMS."""
    with pytest.raises(InputFileError, match="malformed"):
        input_files.get_sandbox_names(["https://[bad/f"])


def read_pilot_input_files(tf: str) -> Any:
    """Read the value from the envfile."""
    envfile = TaskforceDirLogic.create(tf) / TaskforceDirLogic.envfile_name
    prefix = "export EWMS_PILOT_INPUT_FILES="
    (line,) = [ln for ln in envfile.read_text().splitlines() if ln.startswith(prefix)]
    return json.loads(shlex.split(line.removeprefix(prefix))[0])


########################################################################################
# integration with the starter


def make_taskforce(tf: str, url: str) -> dict:
    """Make the attrs that the WMS gives."""
    return dict(
        taskforce_uuid=tf,
        n_workers=1,
        pilot_config=dict(
            tag="x", image_source="cvmfs", environment={}, input_files=[url]
        ),
        worker_config=dict(
            do_transfer_worker_stdouterr=False,
            max_worker_runtime=1,
            n_cores=1,
            priority=1,
            worker_disk=1,
            worker_memory=1,
            condor_requirements="",
        ),
    )


@patch("tms.scalar.starter.get_schedd", new=MagicMock())
@patch("tms.scalar.starter.is_taskforce_still_pending_starter", new=AsyncMock())
@patch("htcondor.Submit", new=MagicMock())
async def test_start_all(tf: str, base: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed download is reported, then the next taskforce is started."""
    monkeypatch.setattr(scalar, "ENV", dc.replace(ENV, TMS_ERROR_WAIT=0))
    caller = MagicMock(
        get_next_to_start=AsyncMock(
            side_effect=[
                make_taskforce("bad", f"{base}/missing/f?{SECRET}"),
                make_taskforce(tf, f"{base}/ok/f?{SECRET}"),
                None,
            ]
        ),
        notify_failed_condor_submit=AsyncMock(),
        confirm_condor_submit=AsyncMock(),
    )
    monkeypatch.setattr(scalar, "EWMSCaller", caller)
    schedd = MagicMock()

    await scalar.start_all(schedd, MagicMock())

    _, failed_uuid, error = caller.notify_failed_condor_submit.await_args.args
    assert failed_uuid == "bad"
    assert "404" in error and SECRET not in error

    schedd.submit.assert_called_once()
    _, ok_uuid, attrs = caller.confirm_condor_submit.await_args.args
    assert ok_uuid == tf
    assert attrs["submit_dict"]["transfer_input_files"].split(",") == [
        str(inputs_dir(tf) / "f"),
        str(TaskforceDirLogic.create(tf) / TaskforceDirLogic.envfile_name),
    ]
    assert read_pilot_input_files(tf) == ["f"]
