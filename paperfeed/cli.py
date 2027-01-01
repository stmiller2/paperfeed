"""Command line entry point. `paperfeed` opens the app; COMMANDS has the others."""
import argparse
import logging
import signal
import sys
import threading
import webbrowser
import zipfile

from paperfeed import autostart, backup, db

COMMANDS = """commands:
  open             open the app (the default)
  update           fetch new papers without opening the app
  autostart        run in the background from login on (macOS); --off undoes it
  restart          restart the background app, for example after changing the code
  backup           back up ratings and settings now; done weekly by itself
  restore [FILE]   put back the latest backup, or the one given"""


def start():
    parser = argparse.ArgumentParser(prog="paperfeed", epilog=COMMANDS, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="open", metavar="command",
                        choices=["open", "update", "autostart", "restart", "backup", "restore"])
    parser.add_argument("file", nargs="?", help="for restore: the backup to put back")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--off", action="store_true", help="for autostart: no longer run in the background")
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser window")
    args = parser.parse_args()
    url = f"http://127.0.0.1:{args.port}"

    if args.command == "autostart" and args.off:
        autostart.turn_off()
        print("paperfeed no longer runs in the background.")
    elif args.command == "autostart":
        autostart.turn_on(args.port)
        print(f"paperfeed now runs in the background, and starts when you log in: {url}")
        if not args.no_browser:
            webbrowser.open(url)
    elif args.command == "restart":
        print(f"Restarted: http://127.0.0.1:{autostart.restart()}")
    elif args.command == "restore":
        put_back(args.file, args.port)
    elif args.command == "open" and autostart.is_running(args.port):
        print(f"paperfeed is already running at {url}")
        if not args.no_browser:
            webbrowser.open(url)
    else:
        work(args, url)


def put_back(file, port):
    if autostart.is_on() or autostart.is_running(port):
        sys.exit("Stop paperfeed first: paperfeed autostart --off, or Ctrl+C in its terminal.")
    try:
        source, aside = backup.restore(file)
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        sys.exit(str(error))
    print(f"Restored {source}" + (f"\nWhat was there before is in {aside}" if aside else "")
          + "\nStart paperfeed to fetch the other papers again.")


def work(args, url):
    """The commands that need the database."""
    from paperfeed import ingest
    db.create_tables()
    if args.command == "backup":
        print(f"Saved {backup.back_up()}")
        return
    ingest.restore_wrongly_dropped()
    if args.command == "update":
        ingest.run_update(progress=print)
        backup.if_due()
        return

    from paperfeed import ranking
    from paperfeed.web import app, keep_up

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))       # how launchd stops it: close the database properly
    threading.Thread(target=keep_up, daemon=True).start()
    threading.Thread(target=ranking.warm, daemon=True).start()
    print(f"paperfeed is running at {url}\nData folder: {db.data_dir()}\nPress Ctrl+C to stop.")
    if args.no_browser:
        logging.getLogger("werkzeug").setLevel(logging.WARNING)     # no line in the log for every request
    else:
        threading.Timer(0.3, webbrowser.open, args=[url]).start()
    app.run(host="127.0.0.1", port=args.port, threaded=True)
