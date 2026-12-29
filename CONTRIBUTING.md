# Contributing

Use stable Rust and Python 3.10+. The native DSP has no third-party dependencies.
The controller uses the installed GTK3 Python runtime; audio tools are external
processes using the PulseAudio-compatible server.

Run the offline verification commands in README before proposing changes.
All audio routing changes must preserve private recovery receipts before mutation.
Never route the processed playback stream back into its own capture sink.
Keep stereo limiter gains linked, silence-gated auto gain bounded, and offline
tests independent of a desktop session. Do not claim equal perceptual loudness or
true-peak compliance from RMS/sample-peak tests.

The GUI uses a worker executor for audio commands and GLib callbacks for rendering,
so device discovery and service operations do not block the GTK main loop.
