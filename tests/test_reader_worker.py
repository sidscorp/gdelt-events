"""Generation split from the public reader. WSGI stubs and route checks; nothing is served or generated."""
import sys
from pathlib import Path

import pytest
from flask import Flask
from werkzeug.test import Client
from werkzeug.wrappers import Response

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT))

import serve  # noqa: E402
from pipeline import prewarm_briefings as pw  # noqa: E402
from routes import api_briefing, api_radar  # noqa: E402


def stub(environ, start_response):
    return Response("reached")(environ, start_response)


GENERATION = list(serve.GENERATION_PATHS)
OTHER = [("GET", "/"), ("GET", "/api/now"), ("GET", "/api/daily"), ("GET", "/api/radar"),
         ("POST", "/api/briefing"), ("POST", "/api/pageview"), ("POST", "/api/now/"), ("GET", "/api/articles")]


@pytest.mark.parametrize("path", GENERATION)
def test_generation_reaches_only_the_worker(path):
    assert Client(serve.split_app(stub, True)).post(path).text == "reached"
    assert Client(serve.split_app(stub, False)).post(path).status_code == 405


@pytest.mark.parametrize(("method", "path"), OTHER)
def test_everything_else_is_public_and_not_the_workers(method, path):
    assert Client(serve.split_app(stub, False)).open(path, method=method).text == "reached"
    assert Client(serve.split_app(stub, True)).open(path, method=method).status_code == 404


@pytest.mark.parametrize("path", GENERATION)
def test_the_worker_still_demands_the_token(path, monkeypatch):
    monkeypatch.setenv("GDELT_BRIEFING_WORKER_TOKEN", "secret")
    app = Flask(__name__)
    app.register_blueprint(api_briefing.bp)
    app.register_blueprint(api_radar.bp)
    client = Client(serve.split_app(app, True))
    path += "?date=2026-12-01" if path == "/api/daily" else ""
    assert client.post(path).status_code == 403
    assert client.post(path, headers={"X-GDELT-Briefing-Token": "wrong"}).status_code == 403


@pytest.fixture
def served(monkeypatch):
    """run() with the app, the threads and the server replaced."""
    calls = {"serve": [], "threads": []}
    monkeypatch.setattr(serve, "serve", lambda application, **kw: calls["serve"].append((application, kw)))
    for module, name, function in (("app", "app", None), ("pageviews", "start_retention_worker", "retention"),
                                   ("pill_worker", "start_worker", "pills")):
        fake = type(sys)(module)
        setattr(fake, name, stub if function is None else lambda f=function: calls["threads"].append(f))
        monkeypatch.setitem(sys.modules, module, fake)
    monkeypatch.delenv("GDELT_DISABLE_WORKERS", raising=False)
    monkeypatch.delenv("GDELT_READER_ROOT", raising=False)
    monkeypatch.delenv("GDELT_DASH_PORT", raising=False)
    yield calls
    import os
    os.environ.pop("GDELT_READER_ROOT", None)


@pytest.mark.parametrize(("argv", "isolated", "threads", "host", "port"), [
    ([], False, ["pills", "retention"], "0.0.0.0", 8015),
    (["--port", "8016"], False, ["pills", "retention"], "0.0.0.0", 8016),
    ([], True, ["retention"], "0.0.0.0", 8015),
    (["--public-reader"], True, ["retention"], "0.0.0.0", 8015),
    (["--public-reader", "--reader-root", "/tmp/pub"], False, ["retention"], "0.0.0.0", 8015),
    (["--briefing-worker"], False, [], "127.0.0.1", 8017),
    (["--briefing-worker", "--port", "8020"], True, [], "127.0.0.1", 8020),
    (["--briefing-worker", "--reader-root", "/tmp/pub"], False, [], "127.0.0.1", 8017),
])
def test_roles_choose_their_threads_and_address(served, monkeypatch, tmp_path, argv, isolated, threads,
                                                host, port):
    if isolated:
        monkeypatch.setenv("GDELT_READER_ROOT", str(tmp_path))
    serve.main(argv)
    application, options = served["serve"][0]
    assert served["threads"] == threads and (options["host"], options["port"]) == (host, port)
    assert options["threads"] == (2 if "--briefing-worker" in argv else 4)
    assert (application is stub) is not bool({"--briefing-worker", "--public-reader"} & set(argv))
    if "--reader-root" in argv:
        import os
        assert os.environ["GDELT_READER_ROOT"] == "/tmp/pub"


@pytest.mark.parametrize("argv", [
    ["--briefing-worker", "--public-reader"], ["--briefing-worker", "--port", "8015"],
    ["--briefing-worker", "--port", "8016"],
])
def test_a_worker_never_takes_a_dashboard_port_or_both_roles(served, argv):
    with pytest.raises(SystemExit):
        serve.main(argv)
    assert not served["serve"]


@pytest.mark.parametrize("argv", [
    ["--generation-port", "8015"], ["--generation-port", "8016"], ["--generation-port", "0"],
    ["--port", "8016", "--generation-port", "8017"],
])
def test_an_unsafe_generation_port_is_refused(monkeypatch, argv):
    monkeypatch.setattr(sys, "argv", ["prewarm", *argv])
    monkeypatch.setattr(pw, "cache_plan", lambda: pytest.fail("got past the arguments"))
    with pytest.raises(SystemExit) as stopped:
        pw.main()
    assert stopped.value.code == 2


@pytest.mark.parametrize(("argv", "port"), [([], 8015), (["--generation-port", "8017"], 8017)])
def test_generation_requests_go_to_the_chosen_port(monkeypatch, argv, port):
    monkeypatch.setattr(sys, "argv", ["prewarm", "--now-only", "--all-slots", "--no-timeline", *argv])
    monkeypatch.setattr(pw, "current_version", lambda: "1")
    monkeypatch.setattr(pw, "cache_plan", lambda: [])
    monkeypatch.setattr(pw, "regen_cap", lambda: 1)
    urls = []
    monkeypatch.setattr(pw, "warm_now", lambda view, base_url, **kw: urls.append(base_url))
    monkeypatch.setattr(pw, "run_products", lambda tasks, **kw: [fn() for _, fn in tasks] and pw.RunReport())
    try:
        pw.main()
    except SystemExit:
        pass
    assert urls and set(urls) == {f"http://localhost:{port}"}
