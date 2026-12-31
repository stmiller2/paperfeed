"""Command line entry point: `paperfeed` opens the app, `paperfeed update` fetches without it."""
import argparse
import threading
import webbrowser

from paperfeed import db, ingest, ranking


def start():
    parser = argparse.ArgumentParser(prog="paperfeed")
    parser.add_argument("command", nargs="?", default="open", choices=["open", "update"])
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser window")
    args = parser.parse_args()
    db.create_tables()
    ingest.restore_wrongly_dropped()

    if args.command == "update":
        ingest.run_update(progress=print)
        return

    from paperfeed.web import app, update_if_due

    update_if_due()
    threading.Thread(target=ranking.warm, daemon=True).start()
    url = f"http://127.0.0.1:{args.port}"
    print(f"paperfeed is running at {url}\nData folder: {db.data_dir()}\nPress Ctrl+C to stop.")
    if not args.no_browser:
        threading.Timer(0.3, webbrowser.open, args=[url]).start()
    app.run(host="127.0.0.1", port=args.port, threaded=True)
