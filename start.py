"""Double-click start.cmd on Windows or run python start.py."""
import argparse
import socket
import threading
import time
import webbrowser
from pathlib import Path

from startup import HOST


def main():
    parser = argparse.ArgumentParser(description="TraceLoop local demo")
    parser.add_argument("--port", default=8765, type=int)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--startup-project", type=Path, help="One trusted local Spring Boot Maven project")
    parser.add_argument("--check", action="store_true", help="Check imports and any selected local POM")
    args = parser.parse_args()
    try:
        import uvicorn
        from app import create_app
        from startup import build
    except ImportError as exc:
        print(f"Missing dependency: {exc}")
        print("See README.md for setup. Nothing has been installed.")
        return 1
    project = args.startup_project
    if project:
        project = project.absolute()
        if project.drive.startswith("\\\\") or str(project).startswith("//"):
            parser.error("Only a local project directory is supported.")
        try:
            metadata = build.inspect_project(project)
        except build.BuildIssue as exc:
            parser.error(str(exc))
        print(f"Startup project: {metadata['module']}. Building requires confirmation in the workbench.")
    if args.check:
        print("TraceLoop dependencies OK")
        return 0
    if not 1 <= args.port <= 65535:
        parser.error("invalid port")
    host = HOST
    app = create_app(startup_project=project)
    with socket.socket() as sock:
        try:
            sock.bind((host, args.port))
        except OSError:
            print(f"Port {args.port} unavailable. Selecting another local port.")
            sock.bind((host, 0))
        port = sock.getsockname()[1]
        url = f"http://{host}:{port}/"
        if project:
            url += "startup"
        server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, access_log=False,
                                               proxy_headers=False, log_level="warning"))
        print(f"TraceLoop offline   {url}", flush=True)
        print("Keep this window open. Press Ctrl+C to stop.", flush=True)

        def open_dashboard():
            for _ in range(150):
                if server.started:
                    webbrowser.open(url, new=2)
                    return
                time.sleep(0.1)

        if not args.no_browser:
            threading.Thread(target=open_dashboard, daemon=True).start()
        server.run(sockets=[sock])
        return 0 if server.started else 1


if __name__ == "__main__":
    raise SystemExit(main())
