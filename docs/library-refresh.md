# Library updates
#AI_written

Library and Discover check for collection changes every 15 seconds while visible,
and when you return to the tab. Reload an already-open Sasayaki tab once after
installing this change so it receives the new browser code.

Use **Refresh** on Library, or **Refresh library** on Discover, to check the media
folders immediately. A temporary connection failure keeps the last usable view
and shows a retry message. Refresh preserves the current search, filters, view,
selection, scroll position, and playing audio. Discover keeps the current deal;
**re-roll picks** is still the deliberate way to choose another one.

New supported files under the configured media root can appear in Library as
pending, including `DLsite/Audio`. Pending means analysis has not completed. It
does not mean that a transcription, translation, or research job was started.
Discover continues to exclude pending and hidden works from its recommendations.
Files still being copied may appear before their transfer finishes; wait for the
copy to complete before playback or processing.

The small `/library/revision?realm=core|sandbox` response contains only an opaque
revision token. Filesystem events and fixed metadata signatures invalidate the
catalog; a shared one-minute generation also covers missed filesystem events.
Visible clients fetch rows when that token changes. Identical snapshots do not
repaint cards. Background requests share the server's cached generation; only a
manual `refresh=1` request explicitly clears nested catalog caches. The fallback
can take about 75 seconds plus scan time to become visible.

Validation uses invented media and catalog fixtures. It covers warm-cache file
changes, newly added DLsite audio, playback and queue preservation, manual and
foreground refresh, transient failures, and narrow mobile layouts. It does not
claim that every NAS copy tool emits immediate filesystem notifications.

## Statistics maintenance

The NAS statistics check runs every 15 minutes inside the live app container,
with `/media`, `/app/_data`, and `/app/_wiki` set explicitly. It includes DLsite
by default. This is separate from the faster browsing refresh above.

The builder and watchdog share a versioned inventory of media and relevant
subtitle, artwork, and research metadata. Additions, removals, renames, and
completed sidecars can trigger a rebuild, including files copied with old dates.
The watchdog also checks the published report hashes. An unchanged check does
not rewrite reports; a missing or altered output is repaired on the next check.

The builder prepares all reports before replacing files and writes a verified
receipt last. Each replacement is atomic; the three reports are not a single
filesystem transaction. Publication failures restore previous files when possible;
an incomplete generation lacks a valid receipt and is retried. An unavailable
library is an error, not an empty collection. Concurrent builds use local locks.

Routine checks do not run AI analysis or probe media durations. A new file can
therefore appear as pending while counts catch up on the next statistics pass.
These statistics count media files, which can differ from grouped Library cards.
