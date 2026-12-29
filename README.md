# EarTrumpet for Linux

EarTrumpet is a desktop/tray sound controller for PipeWire's PulseAudio-compatible
server, with per-application volume/mute, output selection, a master volume control,
and automatic leveling across normal application/browser playback.

## Automatic leveling

The integrated Rust engine raises quieter audio and attenuates louder audio toward
**−18 dBFS RMS**, with a **−1 dBFS linked-stereo sample-peak limiter**. Gain is bounded
to −24…+18 dB; silence below −60 dBFS does not drive gain upward. The limiter uses
5 ms lookahead. Gradual adaptation avoids abrupt gain jumps.

This is real-time RMS/amplitude leveling, not certified EBU R128 normalization or
true-peak limiting. Recordings will not sound perceptually identical, very quiet
sources can exceed the gain budget, and mixed concurrent applications are leveled
as a combined signal. Direct ALSA/exclusive/JACK clients bypassing the desktop
server, encoded passthrough, and applications explicitly sent to another device
are outside this processing path. Microphone input is never processed or rerouted.

Normal playback is routed:

    applications → EarTrumpet virtual output → Rust leveler → selected physical output

The physical output is capped at 100% to avoid post-limiter amplification.
Existing/newly discovered application streams start at 100%; subsequent manual
per-app adjustments are respected. Application mute states are retained.
Desktop volume keys adjust the physical output through the virtual sink.

## Build and install

Requirements: stable Rust, Python 3.10+, GTK3 Python introspection (`gi`), `pactl`,
`parec`, `pacat`, a running PipeWire/PulseAudio user session and systemd user services.
AppIndicator3 or AyatanaAppIndicator3 enables tray operation; without either,
EarTrumpet uses a normal controller window. No GTK4 development files, Cargo
dependencies, EasyEffects, or root installation are required.

    cargo build --release --offline
    ./target/release/eartrumpet-linux --install
    ~/.local/bin/eartrumpet-linux

Installation writes only:

- `~/.local/lib/eartrumpet-linux/`: integrated controller and processing binary.
- `~/.local/bin/eartrumpet-linux`: application launcher.
- `~/.local/share/applications/eartrumpet-linux.desktop`: application-menu entry.
- `~/.config/autostart/eartrumpet-linux.desktop`: controller/tray login startup.
- `~/.config/systemd/user/eartrumpet-leveling.service`: supervised background engine.

The installer enables leveling immediately and at subsequent logins. Reinstalling
stops the old service before atomically replacing its files. Closing/hiding the
window does not stop leveling. Use the integrated switch or tray menu to pause it.
EarTrumpet does not replace the desktop panel itself or intercept global keybindings.

## Controls and recovery

Launch **EarTrumpet** from the application menu. The window controls automatic
leveling, physical output selection, master volume/mute and per-app volume/mute.
Selecting an output safely stops routing and re-enables it on the chosen device.
Unexpected default-device changes or pipeline failure restore direct routing before
the service retries (up to five failures per minute).

Command-line equivalents:

    eartrumpet-linux --status
    eartrumpet-linux --disable
    eartrumpet-linux --enable
    journalctl --user -u eartrumpet-leveling.service

Original routing/volumes are recorded privately under
`$XDG_RUNTIME_DIR/eartrumpet/state.json` before changes. Disable/normal shutdown
restores routing and unchanged unity-volume settings, preserving manual changes.
The systemd post-stop helper also restores routing after a terminated controller.
It refuses to unload a virtual output owned by a different module.
With no physical device connected, restoration retains its receipt until an output
becomes available; it cannot create a physical fallback.

For manual recovery, first stop the service, then invoke the restore helper:

    systemctl --user stop eartrumpet-leveling.service
    eartrumpet-linux --restore

To undo login startup without deleting application files:

    eartrumpet-linux --disable
    mv ~/.config/autostart/eartrumpet-linux.desktop ~/.config/autostart/eartrumpet-linux.desktop.disabled

## Verification

Offline:

    cargo fmt --all -- --check
    cargo clippy --offline --all-targets -- -D warnings
    cargo test --offline
    python3 -m unittest discover -s tests -v
    python3 -m py_compile app/eartrumpet.py

Tests cover quiet/loud convergence, source transitions, silence/gain bounds,
stereo balance, transients, invalid input and lookahead; controller tests cover
actual pactl JSON, routing exclusions, write-before-change receipts, ownership,
conditional restoration and stream-ID reuse.

Live audio checks require a running desktop audio server. Confirm the service is
active and the default output is `eartrumpet_leveler`; ordinary playback streams
should be on that output, with only `EarTrumpet processed output` on the physical
device. No source media files or browser profiles are altered.

Run the opt-in real-server regression without audible tones:

    python3 tests/live_audio.py --binary ~/.local/lib/eartrumpet-linux/eartrumpet-linux

It creates temporary isolated virtual sinks, sends quiet/loud test tones through
the installed engine, checks their converged RMS and peak ceiling, then removes
only its own sinks. It does not connect those test tones to hardware.
