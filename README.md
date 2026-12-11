# mpdtoxmpp
Publish your currently played MPD song on XMPP

# About

publish what MPD is playing as an XMPP User Tune (XEP-0118).

While MPD is playing, the current track is published on the account's PEP
node. When MPD is paused or stopped, MPD is unreachable, or the daemon exits,
the tune is cleared.

# Install

Copy and rename `config.example` to `config.ini`

```
cp config.example config.ini
```

Install the dependencies

```
pip install slixmpp python-mpd2

or

apt install python3-slixmpp python3-mpd # On Debian or Ubuntu
```

Launch the daemon

```
mpdtoxmpp.py -c /path/to/config.ini [-v]
```
