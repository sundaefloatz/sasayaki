# Persistent player tools and Android layout

## Delivered

The persistent player now provides bookmarks and clips, Markdown export, equalizer presets for Main A, transcript search and cue looping, vibe radio, reading mode, bedside controls, and companion images/scripts. These work while the same A/B media elements remain alive across page navigation. Radio intentionally advances A to the selected next track; the layer is excluded from automatic station choices.

The classic library and persistent player share `player-tools.js`/`player-tools.css` for bookmarks, search, cue loops, reading, bedside and gallery UI. Their small adapters retain each player's existing transport. The former classic bookmark/reading/bedside/gallery implementations were removed. `player-radio.js` supplies one station-selection implementation. EQ presets are shared through `player-engine.js`; the persistent engine inserts the four filters into A's existing graph before its deck gain. B and master gain remain independent.

Radio prefers unheard playable neighbors, respects explicit play-next/add-to-queue requests, and excludes remote metadata bookmarks. Starting a station from the current A does not restart that track. Running out of neighbors stops the station. A normal manual main-track selection ends the station.

Bookmarks save only after the server confirms success. A failed save retains the previous display; a track change while bookmarks load cannot mix an old work ID with a new position. Clip ranges remain visible on seek bars. Search can seek to its selected match; cue loops can extend with Shift-click and clear on track replacement. Late gallery responses cannot replace a newer tool selection.

## Android-oriented controls

At widths up to 600px, a two-deck full player uses small covers beside titles. Both A and B transport, position and volume fit within a 375×812 viewport. Balance expands the existing slider and left/centre/right presets. A single deck retains its larger cover. The 320px layout has no horizontal overflow.

OS/headset Pause pauses the mix and remembers which decks were playing. Play restores only those decks if their sources still match. A manually paused B stays paused, and a replacement B is never resumed using the old layer's record. Stop pauses both. Separate in-app A/B buttons retain independent transport. Media Session seek offsets are honored. On returning to the app, the audio graph resumes only if a deck is already playing; visibility and navigation never start paused media.

Player tools are reachable from the mini/full player and Settings. Classic recovery remains under the tools menu, with an explicit warning that switching stops the mix and a realm-preserving `shell=0` destination.

## Validation

- `player-engine.test.cjs`: 16 passing cases, including one-shot capture, A/B independence, EQ failure recovery, and OS pause/resume source fencing.
- `player-radio.test.cjs`: 4 passing station-selection cases.
- `player-eq-signal.cjs`: 6 real OfflineAudioContext DSP checks. The 30Hz bass ratio was 1.9834; A EQ left B's signal unchanged; Standard restored neutrality; master gain applied once.
- `player-signal.cjs`: existing 9 pan/gain/mute/fade DSP checks passed.
- `player-parity-browser.cjs`: complete synthetic browser flows for each migrated feature, cue-loop extension/boundary, save failure, delayed bookmark/gallery races, source/element continuity, classic shared adapters, Media Session controls, and 375/320px layout passed with no JavaScript errors.
- `browser_regression.cjs`: existing A/B playback, navigation, download and responsive checks passed against the disposable server.
- `listening-browser.cjs`: existing shell/standalone competition and handover checks passed with Web Locks and forced localStorage fallback; B never wrote listening credit.
- `player-tools-browser.cjs`: recovery destination, keyboard/focus behavior, and manual Continue Listening dismissal passed.

Browser feature tests use generated tones and intercepted bookmark/review/progress/listening writes. No personal media or production history is changed. Offline signal tests inject known buffers because OfflineAudioContext cannot capture HTML media directly; separate browser tests exercise actual media elements.

Screenshots are in the parent workspace's `qa-player-parity` directory: desktop tools/full player, 375px tools/full player, and 320px full player.

## Physical-device check still needed

Headless Chromium verifies UI and Media Session handler behavior, not an actual Android device's lock screen or battery-management policy. On the user's Android phone, verify A+B playback with the screen locked, headset Pause/Play, a manually paused B, browser backgrounding, and sleep-timer completion. No claim of completed physical-phone testing is made.
