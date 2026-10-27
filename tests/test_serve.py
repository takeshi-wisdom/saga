"""Tests for ``saga serve``: port derivation, the request guards (403/401/409/
422), the session/comments endpoints, and a serve→PUT→reopen round trip plus a
server-restart flush. The server is driven directly over loopback (no TTY, no
auto-serve), matching the spec's T8 acceptance."""

import json
import socket
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import pytest

from saga import comments_block, serve
from saga.model import SagaError


def _saga_doc(env: dict) -> str:
    return (
        "<!DOCTYPE html>\n<body>\n<div id='saga-reader'></div>\n"
        f"{comments_block.render_block(env)}\n"
        "<script>\n"
        'window.__sagaData = {"branch":"feature","base":"main"};\n'
        "</script>\n</body>\n"
    )


@pytest.fixture
def saga_file(tmp_path: Path) -> Path:
    path = tmp_path / "saga.html"
    path.write_text(_saga_doc(comments_block.empty_envelope("a1b2c3d4e5f6a7b8")))
    return path


@contextmanager
def _running(path: Path):
    """Start the server in a background thread and yield (base_url, token)."""
    server, port, token = serve.make_server(path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", port, token
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _request(url, *, method="GET", body=None, headers=None, raw=None):
    """Send a request and return ``(status, decoded body)``.

    ``body`` is JSON-encoded; ``raw`` sends bytes verbatim, which is how the
    malformed-payload cases get a body that isn't valid JSON. Passing neither
    sends no body at all — and so no ``Content-Length``.
    """
    if raw is None:
        raw = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=raw, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read() or "null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or "null")


def _content_type(resp) -> str:
    """A response's declared media type, lowercased.

    Media types are case-insensitive, so comparing lowercased keeps the assertion
    from pinning case that carries no meaning. Missing becomes "" rather than
    raising, so an absent header fails as an assertion instead of an
    AttributeError.
    """
    return (resp.headers["Content-Type"] or "").lower()


def _raw_request(port: int, request: str) -> tuple[str, dict]:
    """Send a hand-built request over a bare socket; return ``(status line, body)``.

    Some requests can't be expressed through urllib, which always supplies a
    ``Host`` header and always sends ``Content-Length: 0`` on a body-less PUT.
    The socket timeout matters: a handler that blocks waiting for a body it was
    never told the length of fails here rather than hanging the suite.
    """
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(request.encode())
        chunks = []
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            chunks.append(chunk)
    head, _, body = b"".join(chunks).decode().partition("\r\n\r\n")
    return head.splitlines()[0], json.loads(body)


# --- port derivation ------------------------------------------------------


def test_derive_port_is_deterministic_and_in_range():
    a = serve.derive_port("a1b2c3d4e5f6a7b8")
    b = serve.derive_port("a1b2c3d4e5f6a7b8")
    assert a == b
    assert 49152 <= a <= 65535


def test_derive_port_varies_by_saga_id():
    assert serve.derive_port("aaaa") != serve.derive_port("bbbb")


def test_derive_port_stays_in_range_for_every_saga_id():
    """The modulo is the only thing keeping the port bindable, and an off-by-one
    in it would escape the range for just a handful of ids in ~16k — so check the
    invariant across many ids rather than the one the fixture happens to use."""
    ports = [serve.derive_port(f"saga-{i}") for i in range(100_000)]
    assert min(ports) >= 49152
    assert max(ports) <= 65535


# --- make_server ----------------------------------------------------------


def test_make_server_rejects_a_file_without_a_block(tmp_path):
    plain = tmp_path / "plain.html"
    plain.write_text("<html>no block</html>")
    with pytest.raises(SagaError):
        serve.make_server(plain)


def test_make_server_uses_derived_port_when_free(saga_file):
    server, port, _ = serve.make_server(saga_file)
    try:
        assert port == serve.derive_port("a1b2c3d4e5f6a7b8")
    finally:
        server.server_close()


def test_make_server_honours_an_explicit_port_outside_the_dynamic_range(saga_file):
    # Find a free port below _PORT_LOW: the old bind loop folded such ports
    # into the dynamic range, so --port 4200 silently served elsewhere.
    for wanted in range(20000, serve._PORT_LOW):
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", wanted))
            except OSError:
                continue
        break
    else:
        pytest.skip("no free port below the dynamic range")
    assert wanted < serve._PORT_LOW
    server, port, _ = serve.make_server(saga_file, port=wanted)
    try:
        assert port == wanted
        assert server.server_address[1] == wanted
    finally:
        server.server_close()


def test_make_server_reports_the_bound_port_for_port_zero(saga_file):
    # --port 0 asks the OS for any free port; the returned port must be the
    # one actually bound, not the literal 0, or the printed URL is unusable.
    server, port, _ = serve.make_server(saga_file, port=0)
    try:
        assert port != 0
        assert port == server.server_address[1]
    finally:
        server.server_close()


def test_make_server_fails_loudly_when_the_explicit_port_is_taken(saga_file):
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        taken = holder.getsockname()[1]
        with pytest.raises(SagaError, match=str(taken)):
            serve.make_server(saga_file, port=taken)


# --- endpoints & guards ---------------------------------------------------


def test_session_returns_saga_id_and_token(saga_file):
    with _running(saga_file) as (base, port, token):
        status, body = _request(
            f"{base}/api/session", headers={"Host": f"127.0.0.1:{port}"}
        )
        assert status == 200
        assert body["sagaId"] == "a1b2c3d4e5f6a7b8"
        assert body["token"] == token
        # The client checks the schema it's talking to before trusting the block.
        assert body["schema"] == comments_block.SCHEMA


def test_get_root_serves_the_file_fresh(saga_file):
    with _running(saga_file) as (base, port, _):
        req = urllib.request.Request(f"{base}/", headers={"Host": f"127.0.0.1:{port}"})
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 200
            body = resp.read()
            assert "SAGA:COMMENTS:START" in body.decode()
            assert _content_type(resp) == "text/html; charset=utf-8"
            assert int(resp.headers["Content-Length"]) == len(body)


def test_json_responses_declare_their_type_and_length(saga_file):
    """The response headers are part of what the page gets handed. Content-Length
    is only advisory while this server speaks HTTP/1.0 — under keep-alive a wrong
    one desynchronises the connection — so it's worth pinning before that changes.
    """
    with _running(saga_file) as (base, port, _):
        req = urllib.request.Request(
            f"{base}/api/session", headers={"Host": f"127.0.0.1:{port}"}
        )
        with urllib.request.urlopen(req) as resp:
            body = resp.read()
            assert _content_type(resp) == "application/json"
            assert int(resp.headers["Content-Length"]) == len(body)


def test_bad_origin_is_rejected_403(saga_file):
    with _running(saga_file) as (base, port, _):
        status, _ = _request(
            f"{base}/api/session",
            headers={"Host": f"127.0.0.1:{port}", "Origin": "http://evil.example"},
        )
        assert status == 403


def test_bad_host_is_rejected_403(saga_file):
    with _running(saga_file) as (base, port, _):
        status, _ = _request(f"{base}/api/session", headers={"Host": "evil.example"})
        assert status == 403


def test_put_without_token_is_rejected_401(saga_file):
    with _running(saga_file) as (base, port, _):
        env = comments_block.read_envelope(saga_file)
        status, _ = _request(
            f"{base}/api/comments",
            method="PUT",
            body=env,
            headers={"Host": f"127.0.0.1:{port}"},
        )
        assert status == 401


def test_put_with_wrong_saga_id_is_rejected_409(saga_file):
    with _running(saga_file) as (base, port, token):
        env = comments_block.empty_envelope("wrong-id")
        status, _ = _request(
            f"{base}/api/comments",
            method="PUT",
            body=env,
            headers={"Host": f"127.0.0.1:{port}", "X-Saga-Token": token},
        )
        assert status == 409


def test_put_with_invalid_json_is_rejected_400(saga_file):
    with _running(saga_file) as (base, port, token):
        status, body = _request(
            f"{base}/api/comments",
            method="PUT",
            raw=b"{not json",
            headers={"Host": f"127.0.0.1:{port}", "X-Saga-Token": token},
        )
        assert status == 400
        assert isinstance(body, dict) and body["error"]


def test_put_with_no_content_length_is_rejected_400(saga_file):
    """A client can omit ``Content-Length`` altogether. No length means no body,
    which is a bad request — not a crash parsing a header that isn't there, and
    not a blocking read of a body nobody announced."""
    with _running(saga_file) as (_base, port, token):
        status_line, body = _raw_request(
            port,
            "PUT /api/comments HTTP/1.0\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"X-Saga-Token: {token}\r\n"
            "\r\n",
        )
    assert "400" in status_line
    assert body["error"]


def test_put_to_a_file_missing_sentinels_is_422(saga_file):
    with _running(saga_file) as (base, port, token):
        # Simulate the block being stripped out from under the server.
        saga_file.write_text("<html>no block anymore</html>")
        env = comments_block.empty_envelope("a1b2c3d4e5f6a7b8")
        status, body = _request(
            f"{base}/api/comments",
            method="PUT",
            body=env,
            headers={"Host": f"127.0.0.1:{port}", "X-Saga-Token": token},
        )
        assert status == 422
        assert isinstance(body, dict) and body["error"]


def test_a_malformed_envelope_reports_what_was_wrong(saga_file):
    """The 400 body is what the page shows the reviewer, so it has to carry the
    validation reason itself — a well-formed envelope of a placeholder would pass
    a check that only asks for *some* error string."""
    with _running(saga_file) as (base, port, token):
        status, body = _request(
            f"{base}/api/comments",
            method="PUT",
            body={"sagaId": _SAGA_ID, "inline": [{"path": "a.py", "body": "x"}]},
            headers={"Host": f"127.0.0.1:{port}", "X-Saga-Token": token},
        )
        assert status == 400
        assert "line" in body["error"]


def test_put_updates_the_file_and_reopen_sees_it(saga_file):
    with _running(saga_file) as (base, port, token):
        env = comments_block.read_envelope(saga_file)
        env["inline"] = [
            {
                "id": "c1",
                "path": "a.py",
                "line": 3,
                "side": "RIGHT",
                "body": "needs a docstring",
                "updatedAt": 111,
                "deletedAt": None,
            }
        ]
        env["updatedAt"] = 111
        status, body = _request(
            f"{base}/api/comments",
            method="PUT",
            body=env,
            headers={"Host": f"127.0.0.1:{port}", "X-Saga-Token": token},
        )
        assert status == 200 and body["updatedAt"] == 111
        assert body["ok"] is True

    # Reopen from disk: the comment is now part of the file.
    reopened = comments_block.read_envelope(saga_file)
    assert reopened["inline"][0]["body"] == "needs a docstring"


def test_put_without_an_updated_at_reports_zero(saga_file):
    """The page reconciles its outage buffer against the returned ``updatedAt``,
    so an envelope carrying none must come back as 0 rather than null."""
    with _running(saga_file) as (base, port, token):
        env = comments_block.read_envelope(saga_file)
        del env["updatedAt"]
        status, body = _request(
            f"{base}/api/comments",
            method="PUT",
            body=env,
            headers={"Host": f"127.0.0.1:{port}", "X-Saga-Token": token},
        )
        assert status == 200
        assert body["updatedAt"] == 0


def test_restart_with_new_token_still_flushes(saga_file):
    # First session writes one comment, then "crashes".
    with _running(saga_file) as (base, port, token):
        env = comments_block.read_envelope(saga_file)
        env["overall"] = {"body": "first", "updatedAt": 1, "deletedAt": None}
        _request(
            f"{base}/api/comments",
            method="PUT",
            body=env,
            headers={"Host": f"127.0.0.1:{port}", "X-Saga-Token": token},
        )

    # A fresh server mints a new token; the buffered envelope flushes under it.
    with _running(saga_file) as (base, port, token2):
        env = comments_block.read_envelope(saga_file)
        env["overall"] = {"body": "second", "updatedAt": 2, "deletedAt": None}
        status, _ = _request(
            f"{base}/api/comments",
            method="PUT",
            body=env,
            headers={"Host": f"127.0.0.1:{port}", "X-Saga-Token": token2},
        )
        assert status == 200
    assert comments_block.read_envelope(saga_file)["overall"]["body"] == "second"


# --- the error-response contract ------------------------------------------

_SAGA_ID = "a1b2c3d4e5f6a7b8"


def _authed(port: int, token: str) -> dict:
    return {"Host": f"127.0.0.1:{port}", "X-Saga-Token": token}


# `saga.js` does `throw new Error(j.error || 'request failed')`, so every error
# response is part of the client contract, not just decoration: the documented
# status plus a non-empty string `error`. Drop either and the UI silently
# degrades to a generic "request failed".
_ERROR_CASES = [
    (
        "bad host",
        "GET",
        "/api/session",
        lambda p, t: {"Host": "evil.example"},
        None,
        403,
    ),
    (
        "bad origin",
        "GET",
        "/api/session",
        lambda p, t: {"Host": f"127.0.0.1:{p}", "Origin": "http://evil.example"},
        None,
        403,
    ),
    (
        "missing token",
        "PUT",
        "/api/comments",
        lambda p, t: {"Host": f"127.0.0.1:{p}"},
        {},
        401,
    ),
    ("unknown GET route", "GET", "/nope", _authed, None, 404),
    ("unknown PUT route", "PUT", "/nope", _authed, {}, 404),
    ("unknown POST route", "POST", "/nope", _authed, {}, 404),
    ("sagaId mismatch", "PUT", "/api/comments", _authed, {"sagaId": "wrong"}, 409),
    (
        "malformed envelope",
        "PUT",
        "/api/comments",
        _authed,
        {"sagaId": _SAGA_ID, "inline": [{"path": "a.py"}]},
        400,
    ),
    ("unknown publish mode", "POST", "/api/publish", _authed, {"mode": "banana"}, 400),
]


@pytest.mark.parametrize(
    ("label", "method", "path", "headers", "body", "expected"),
    _ERROR_CASES,
    ids=[case[0] for case in _ERROR_CASES],
)
def test_error_responses_carry_the_status_and_an_error_string(
    saga_file, label, method, path, headers, body, expected
):
    with _running(saga_file) as (base, port, token):
        status, payload = _request(
            f"{base}{path}", method=method, body=body, headers=headers(port, token)
        )
    assert status == expected, label
    assert isinstance(payload, dict), f"{label}: body was not a JSON object"
    assert isinstance(payload.get("error"), str) and payload["error"], label


# --- the loopback guard ---------------------------------------------------


def test_host_with_the_right_port_but_a_foreign_name_is_rejected(saga_file):
    """The actual DNS-rebinding shape: an attacker-controlled name resolving to
    loopback sends the *correct* port, so the hostname check has to reject on its
    own rather than leaning on the port comparison."""
    with _running(saga_file) as (base, port, _):
        status, _payload = _request(
            f"{base}/api/session", headers={"Host": f"evil.example:{port}"}
        )
        assert status == 403


def test_a_request_with_no_host_header_at_all_is_rejected_403(saga_file):
    """HTTP/1.1 requires ``Host``, but nothing stops a hand-rolled client from
    omitting it. The guard has to reject that rather than fall over reading it —
    a missing header must land on the same 403 as a wrong one."""
    with _running(saga_file) as (_base, port, _token):
        status_line, body = _raw_request(port, "GET /api/session HTTP/1.0\r\n\r\n")
    assert "403" in status_line
    assert body["error"]


def test_localhost_host_and_origin_are_accepted(saga_file):
    """``localhost`` is a legitimate loopback name, not just ``127.0.0.1``."""
    with _running(saga_file) as (base, port, _):
        status, body = _request(
            f"{base}/api/session",
            headers={"Host": f"localhost:{port}", "Origin": f"http://localhost:{port}"},
        )
        assert status == 200 and body["sagaId"] == _SAGA_ID


def test_loopback_ip_origin_is_accepted(saga_file):
    with _running(saga_file) as (base, port, _):
        status, body = _request(
            f"{base}/api/session",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://127.0.0.1:{port}",
            },
        )
        assert status == 200 and body["sagaId"] == _SAGA_ID


def _rejected_write_attempt(saga_file: Path) -> dict:
    env = comments_block.read_envelope(saga_file)
    env["overall"] = {"body": "must not be written", "updatedAt": 9, "deletedAt": None}
    env["updatedAt"] = 9
    return env


def test_rejected_host_does_not_write_the_file(saga_file):
    """A 403 must also *stop* the request. If the guard reports failure to the
    client but returns success to the handler, the write still lands — which
    asserting on the status code alone cannot detect."""
    before = saga_file.read_text()
    with _running(saga_file) as (base, port, token):
        status, _payload = _request(
            f"{base}/api/comments",
            method="PUT",
            body=_rejected_write_attempt(saga_file),
            headers={"Host": "evil.example", "X-Saga-Token": token},
        )
        assert status == 403
    assert saga_file.read_text() == before


def test_rejected_origin_does_not_write_the_file(saga_file):
    before = saga_file.read_text()
    with _running(saga_file) as (base, port, token):
        status, _payload = _request(
            f"{base}/api/comments",
            method="PUT",
            body=_rejected_write_attempt(saga_file),
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": "http://evil.example",
                "X-Saga-Token": token,
            },
        )
        assert status == 403
    assert saga_file.read_text() == before


def test_publish_agent_returns_the_envelope(saga_file):
    env = comments_block.read_envelope(saga_file)
    env["inline"] = [
        {
            "id": "c1",
            "path": "a.py",
            "line": 3,
            "side": "RIGHT",
            "body": "hi",
            "updatedAt": 1,
            "deletedAt": None,
        }
    ]
    comments_block.write_envelope(saga_file, env)
    with _running(saga_file) as (base, port, token):
        status, body = _request(
            f"{base}/api/publish",
            method="POST",
            body={"mode": "agent"},
            headers={"Host": f"127.0.0.1:{port}", "X-Saga-Token": token},
        )
        assert status == 200
        assert body["ok"] is True
        assert body["comments"]["inline"][0]["body"] == "hi"
        assert body["comments"]["branch"] == "feature"


# --- publish: the GitHub mode ---------------------------------------------
#
# `create_github_review` is faked here (it is itself covered against a faked gh
# in test_comments.py); what these tests pin is the server's half — the mode
# dispatch, the error mapping, and the guard in front of an irreversible action.


def _fake_publish(monkeypatch, *, error: str | None = None) -> list[tuple]:
    """Stand in for create_github_review, recording every call it receives."""
    calls: list[tuple] = []

    def fake(repo_root, envelope, meta):
        calls.append((repo_root, envelope, meta))
        if error:
            raise SagaError(error)
        return "Created a PENDING review on PR #7 (1 comment)."

    monkeypatch.setattr(serve, "create_github_review", fake)
    return calls


def test_publish_github_returns_the_review_summary(saga_file, monkeypatch):
    calls = _fake_publish(monkeypatch)
    with _running(saga_file) as (base, port, token):
        status, body = _request(
            f"{base}/api/publish",
            method="POST",
            body={"mode": "github"},
            headers=_authed(port, token),
        )
    assert status == 200 and body["ok"] is True
    assert "PR #7" in body["summary"]
    # The envelope and branch come off disk — the request body only picks a mode,
    # so it cannot smuggle in comments that were never saved to the file.
    _root, envelope, meta = calls[0]
    assert envelope["sagaId"] == _SAGA_ID
    assert meta["branch"] == "feature"


def test_publish_github_runs_gh_at_the_repo_root(saga_file, git_repo, monkeypatch):
    """``{owner}/{repo}`` only resolves if gh runs inside the repo, so the server
    resolves the root rather than handing over whatever directory it happened to
    be started from — which may be several levels down."""
    calls = _fake_publish(monkeypatch)
    subdir = git_repo / "deep" / "nested"
    subdir.mkdir(parents=True)
    monkeypatch.chdir(subdir)
    with _running(saga_file) as (base, port, token):
        status, _body = _request(
            f"{base}/api/publish",
            method="POST",
            body={"mode": "github"},
            headers=_authed(port, token),
        )
    assert status == 200
    assert calls[0][0].resolve() == git_repo.resolve()


def test_publish_github_maps_a_failure_to_502(saga_file, monkeypatch):
    """A publish failure is upstream's, not the client's: 502, with the reason
    passed through so the page can show it."""
    _fake_publish(monkeypatch, error="could not find an open PR for branch 'feature'")
    with _running(saga_file) as (base, port, token):
        status, body = _request(
            f"{base}/api/publish",
            method="POST",
            body={"mode": "github"},
            headers=_authed(port, token),
        )
    assert status == 502
    assert "open PR" in body["error"]


_REJECTED_PUBLISH = [
    ("bad host", lambda p, t: {"Host": "evil.example", "X-Saga-Token": t}),
    (
        "bad origin",
        lambda p, t: {
            "Host": f"127.0.0.1:{p}",
            "Origin": "http://evil.example",
            "X-Saga-Token": t,
        },
    ),
    ("missing token", lambda p, t: {"Host": f"127.0.0.1:{p}"}),
]


@pytest.mark.parametrize(
    ("label", "headers"), _REJECTED_PUBLISH, ids=[c[0] for c in _REJECTED_PUBLISH]
)
def test_a_rejected_publish_never_reaches_github(
    saga_file, monkeypatch, label, headers
):
    """A rejected POST must *stop*, not merely report the rejection.

    Publishing is the one route with an effect outside this machine — it posts a
    review to a real PR — and it is irreversible. If a guard reports failure to
    the client but returns success to the handler, the publish still happens;
    asserting on the status code alone cannot tell the two apart, because the
    client has already read its 403 by then.
    """
    calls = _fake_publish(monkeypatch)
    with _running(saga_file) as (base, port, token):
        status, _payload = _request(
            f"{base}/api/publish",
            method="POST",
            body={"mode": "github"},
            headers=headers(port, token),
        )
        assert status in (401, 403), label
    assert calls == [], f"{label}: rejected, but the review was published anyway"


def test_publish_with_invalid_json_is_rejected_400(saga_file):
    with _running(saga_file) as (base, port, token):
        req = urllib.request.Request(
            f"{base}/api/publish",
            data=b"{not json",
            method="POST",
            headers=_authed(port, token),
        )
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(req)
        assert excinfo.value.code == 400


def test_publish_with_a_non_object_body_is_rejected_400(saga_file):
    """Valid JSON that isn't an object has no ``mode`` to read; that is a bad
    request, not a crash."""
    with _running(saga_file) as (base, port, token):
        status, body = _request(
            f"{base}/api/publish",
            method="POST",
            body=["github"],
            headers=_authed(port, token),
        )
        assert status == 400 and body["error"]


# --- make_server: sagaId, unreadable files, port scanning -----------------


def test_make_server_rejects_a_saga_without_an_id(tmp_path):
    """The sagaId is what derives the port and scopes localStorage; a saga from
    an older version without one cannot be served."""
    path = tmp_path / "saga.html"
    env = comments_block.empty_envelope("")
    path.write_text(_saga_doc(env))
    with pytest.raises(SagaError, match="no sagaId"):
        serve.make_server(path)


def test_make_server_reports_an_unreadable_file(tmp_path):
    with pytest.raises(SagaError, match="could not read"):
        serve.make_server(tmp_path)  # a directory, not a file


def test_make_server_scans_upward_when_the_derived_port_is_taken(saga_file):
    """A stable port is a nicety, not a requirement: if it's taken the bind
    scans up rather than failing."""
    first, port, _ = serve.make_server(saga_file)
    try:
        assert port == serve.derive_port(_SAGA_ID)
        second, next_port, _ = serve.make_server(saga_file)
        second.server_close()
        assert next_port == port + 1
    finally:
        first.server_close()


def test_make_server_honours_an_explicit_port(saga_file):
    """``--port`` overrides the derived one."""
    wanted = serve.derive_port("a-different-saga")
    assert wanted != serve.derive_port(_SAGA_ID)
    server, port, _ = serve.make_server(saga_file, port=wanted)
    try:
        assert port == wanted
    finally:
        server.server_close()


def test_make_server_reports_when_no_port_is_free(saga_file, monkeypatch):
    """Exhausting the range is fatal — and the scan must terminate rather than
    spin forever looking for a port."""

    class AlwaysBusy(serve.SagaServer):
        def __init__(self, *args, **kwargs):
            raise OSError("address already in use")

    monkeypatch.setattr(serve, "SagaServer", AlwaysBusy)
    with pytest.raises(SagaError, match="no free port"):
        serve.make_server(saga_file)


# --- serve(): the foreground loop -----------------------------------------


@pytest.fixture
def foreground(monkeypatch) -> list[str]:
    """Drive serve()'s foreground loop without blocking: record any browser URL,
    and end the loop the way a reviewer does — with Ctrl-C."""
    opened: list[str] = []
    monkeypatch.setattr(serve.webbrowser, "open", lambda url: opened.append(url))

    def interrupt(self):
        raise KeyboardInterrupt

    monkeypatch.setattr(serve.SagaServer, "serve_forever", interrupt)
    return opened


def test_serve_announces_the_url_and_opens_it(saga_file, foreground, capsys):
    serve.serve(saga_file)
    err = capsys.readouterr().err
    url = f"http://127.0.0.1:{serve.derive_port(_SAGA_ID)}/"
    assert url in err
    assert foreground == [url]
    # Ctrl-C is the documented way to stop, and it stops cleanly.
    assert "stopped." in err


def test_serve_tells_the_reviewer_how_to_act_on_comments(saga_file, foreground, capsys):
    """A bare URL doesn't say what to do with the comments once they're written,
    so the banner names both follow-ups — with the file path, since it isn't the
    default one here."""
    serve.serve(saga_file)
    err = capsys.readouterr().err
    assert f"saga comments push {saga_file}" in err
    assert f"saga comments read {saga_file}" in err


def test_serve_omits_a_redundant_path_for_the_default_file(
    tmp_path, monkeypatch, foreground, capsys
):
    monkeypatch.chdir(tmp_path)
    Path("saga.html").write_text(_saga_doc(comments_block.empty_envelope(_SAGA_ID)))
    serve.serve("saga.html")
    err = capsys.readouterr().err
    assert "saga comments push" in err
    assert "saga comments push saga.html" not in err


def test_serve_no_open_browser_leaves_the_browser_alone(saga_file, foreground):
    serve.serve(saga_file, open_browser=False)
    assert foreground == []


def test_serve_honours_an_explicit_port(saga_file, foreground, capsys):
    wanted = serve.derive_port("a-different-saga")
    serve.serve(saga_file, port=wanted, open_browser=False)
    assert f"http://127.0.0.1:{wanted}/" in capsys.readouterr().err
