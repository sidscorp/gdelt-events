"""Windows-compatible WSGI server for the GDELT dashboard.

Uses waitress (pure-Python, works on Windows) instead of gunicorn (Unix-only).
Starts pill backfill and pageview retention at boot.

Usage:
    python serve.py              # production on port 8015
    python serve.py --port 8016  # preprod on port 8016
"""

import argparse
import logging
import os

from waitress import serve
from werkzeug.wrappers import Response

import _paths  # noqa: F401  (puts the repository on the path)
from pipeline import reader_publication

GENERATION_PATHS = ("/api/now", "/api/daily", "/api/radar")
RESERVED_PORTS = (8015, 8016)
WORKER_PORT = 8017


def split_app(application, worker):
    """Generation requests go to the worker and nowhere else; token checks stay as they are."""
    def split(environ, start_response):
        generation = (environ.get("REQUEST_METHOD") == "POST"
                      and environ.get("PATH_INFO", "") in GENERATION_PATHS)
        if worker and not generation:
            return Response("Not found", status=404)(environ, start_response)
        if not worker and generation:
            return Response("Method not allowed", status=405)(environ, start_response)
        return application(environ, start_response)

    return split


def run(port, *, worker=False, public=False):
    from app import app
    from pageviews import start_retention_worker
    from pill_worker import start_worker

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    application = split_app(app, worker) if worker or public else app
    # GDELT_DISABLE_WORKERS=1 runs a read-only-ish instance without the pill
    # backfill writer thread (not needed for some dev/preview scenarios).
    if not worker and not os.environ.get("GDELT_DISABLE_WORKERS"):
        # The pill writer opens the pipeline database, which an isolated reader must not.
        if not reader_publication.configured_root():
            start_worker()
        start_retention_worker()
    # 4 threads on the briefing worker too: prewarm holds up to 2 concurrent
    # generation POSTs, leaving spare threads for health probes (/api/warmstate).
    serve(application, host="127.0.0.1" if worker else "0.0.0.0", port=port, threads=4)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=None)
    role = parser.add_mutually_exclusive_group()
    role.add_argument("--briefing-worker", action="store_true",
                      help="only generation POSTs, on localhost")
    role.add_argument("--public-reader", action="store_true", help="refuse generation POSTs")
    parser.add_argument("--reader-root", default=None,
                        help="published reader catalog directory (sets GDELT_READER_ROOT)")
    args = parser.parse_args(argv)
    if args.reader_root:
        os.environ["GDELT_READER_ROOT"] = args.reader_root
    port = args.port
    if port is None:
        port = WORKER_PORT if args.briefing_worker else int(os.environ.get("GDELT_DASH_PORT") or 8015)
    if args.briefing_worker and port in RESERVED_PORTS:
        parser.error("the briefing worker cannot take a dashboard port")
    run(port, worker=args.briefing_worker, public=args.public_reader)


if __name__ == "__main__":
    main()
