#!/usr/bin/env python3
"""mpdtoxmpp: publish what MPD is playing as an XMPP User Tune (XEP-0118).

While MPD is playing, the current track is published on the account's PEP
node. When MPD is paused or stopped, MPD is unreachable, or the daemon exits,
the tune is cleared.

Requirements:  pip install slixmpp python-mpd2
Usage:         mpdtoxmpp.py -c /path/to/config.ini [-v]
"""

import argparse
import asyncio
import configparser
import logging
import signal
import sys
from contextlib import suppress
from pathlib import Path

import slixmpp
from mpd.asyncio import MPDClient
from mpd.base import MPDError
from slixmpp.exceptions import IqError, IqTimeout

DEFAULT_CONFIG = Path("~/.config/mpdtoxmpp/config.ini").expanduser()
RECONNECT_DELAY = 10  # seconds, for both MPD and XMPP

log = logging.getLogger("mpdtoxmpp")
_UNSET = object()


def _text(value):
    """MPD tags may be missing, a string, or a list (repeated tags)."""
    if not value:
        return None
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value)
    return str(value)


def build_tune(status, song):
    """Return kwargs for publish_tune(), or None when nothing is playing."""
    if status.get("state") != "play" or not song:
        return None

    title = _text(song.get("title")) or Path(song.get("file", "")).stem or None
    tune = {
        "artist": _text(song.get("artist")) or _text(song.get("albumartist")),
        "title": title,
        "source": _text(song.get("album")),
    }

    track = _text(song.get("track"))
    if track:
        tune["track"] = track.split("/")[0]  # MPD may give "3/12"

    duration = song.get("duration") or status.get("duration")
    try:
        tune["length"] = int(round(float(duration)))
    except (TypeError, ValueError):
        pass

    tune = {k: v for k, v in tune.items() if v}
    return tune or None


class TuneDaemon:
    def __init__(self, cfg):
        self.cfg = cfg
        self.stopping = asyncio.Event()
        self.lock = asyncio.Lock()
        self.online = False
        self.desired = None  # tune MPD wants published (None = cleared)
        self.published = _UNSET  # what the server currently has

        xmpp = slixmpp.ClientXMPP(cfg["xmpp_account"], cfg["xmpp_password"])
        xmpp.register_plugin("xep_0118")  # User Tune (pulls in PEP)
        xmpp.add_event_handler("session_start", self.on_session_start)
        xmpp.add_event_handler("disconnected", self.on_disconnected)
        xmpp.add_event_handler("connection_failed", self.on_connection_failed)
        xmpp.add_event_handler("failed_auth", self.on_failed_auth)
        self.xmpp = xmpp

    # ---- XMPP ---------------------------------------------------------

    async def on_session_start(self, _event):
        log.info("XMPP session started as %s", self.xmpp.boundjid)
        self.xmpp.send_presence()
        self.online = True
        self.published = _UNSET  # force a resync after (re)connect
        await self.sync()

    def on_disconnected(self, _event=None):
        # slixmpp reconnects by itself; session_start fires again afterwards.
        self.online = False
        self.published = _UNSET

    def on_connection_failed(self, reason=None):
        log.error("XMPP connection failed: %s", reason)

    def on_failed_auth(self, _event=None):
        log.error("XMPP authentication failed: check account and password")

    async def sync(self):
        """Push the desired tune to the server if it changed."""
        async with self.lock:
            if not self.online or self.desired == self.published:
                return
            try:
                if self.desired is None:
                    await self.xmpp.plugin["xep_0118"].stop()
                    log.info("Tune cleared")
                else:
                    await self.xmpp.plugin["xep_0118"].publish_tune(**self.desired)
                    log.info(
                        "Tune published: %s - %s",
                        self.desired.get("artist", "?"),
                        self.desired.get("title", "?"),
                    )
                self.published = self.desired
            except (IqError, IqTimeout) as exc:
                log.warning("Could not update tune: %s", exc)

    # ---- MPD ----------------------------------------------------------

    async def refresh_from_mpd(self, client):
        status = await client.status()
        song = await client.currentsong() if status.get("state") == "play" else {}
        self.desired = build_tune(status, song)
        await self.sync()

    async def mpd_loop(self):
        while True:
            client = MPDClient()
            try:
                await client.connect(self.cfg["mpd_host"], self.cfg["mpd_port"])
                if self.cfg["mpd_password"]:
                    await client.password(self.cfg["mpd_password"])
                log.info(
                    "Connected to MPD at %s:%s",
                    self.cfg["mpd_host"],
                    self.cfg["mpd_port"],
                )
                await self.refresh_from_mpd(client)
                async for _subsystem in client.idle(["player"]):
                    await self.refresh_from_mpd(client)
            except (MPDError, OSError, asyncio.TimeoutError) as exc:
                log.warning("MPD error: %s", exc)
            finally:
                with suppress(Exception):
                    client.disconnect()

            # MPD is gone: do not leave a stale tune behind.
            self.desired = None
            await self.sync()
            await asyncio.sleep(RECONNECT_DELAY)

    # ---- lifecycle ----------------------------------------------------

    async def run(self):
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self.stopping.set)

        self.xmpp.connect()
        mpd_task = asyncio.create_task(self.mpd_loop())

        await self.stopping.wait()
        log.info("Shutting down")

        mpd_task.cancel()
        with suppress(asyncio.CancelledError):
            await mpd_task

        self.desired = None
        with suppress(Exception):
            await asyncio.wait_for(self.sync(), 5)
        with suppress(Exception):
            await asyncio.wait_for(self.xmpp.disconnect(), 5)


def load_config(path):
    parser = configparser.ConfigParser()
    if not parser.read(path):
        sys.exit(f"Cannot read config file: {path}")
    try:
        mpd, xmpp = parser["mpd"], parser["xmpp"]
        cfg = {
            "mpd_host": mpd.get("host", "localhost"),
            "mpd_port": mpd.getint("port", 6600),
            "mpd_password": mpd.get("password", ""),
            "xmpp_account": xmpp["account"],
            "xmpp_password": xmpp["password"],
        }
    except (KeyError, ValueError) as exc:
        sys.exit(f"Invalid config ({path}): {exc!r}")
    return cfg


async def amain(cfg):
    # slixmpp binds to the running event loop when the client is created, so
    # the daemon must be built inside the loop (not before asyncio.run()).
    await TuneDaemon(cfg).run()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("-c", "--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    cfg = load_config(Path(args.config).expanduser())
    asyncio.run(amain(cfg))


if __name__ == "__main__":
    main()