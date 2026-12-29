#!/usr/bin/python3
"""EarTrumpet sound controller and supervised, reversible leveling service."""
import argparse
import concurrent.futures
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time

SINK = "eartrumpet_leveler"
APP_ID = "dev.eartrumpet.Leveler"
SERVICE = "eartrumpet-leveling.service"
UNITY = 65536
RUNTIME = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "eartrumpet"
STATE = RUNTIME / "state.json"
ENGINE = Path(os.environ.get("EARTRUMPET_ENGINE", str(Path(__file__).with_name("eartrumpet-linux"))))


def command(*args, check=True):
    result = subprocess.run(args, capture_output=True, text=True, timeout=8)
    if check and result.returncode:
        raise RuntimeError(f"{args[0]}: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip()


def pactl(*args, check=True):
    return command("pactl", *map(str, args), check=check)


def listing(kind):
    data = json.loads(pactl("--format=json", "list", kind))
    if not isinstance(data, list):
        raise RuntimeError(f"Unsupported pactl {kind} response")
    return data


def volumes(item):
    return [int(channel["value"]) for channel in item["volume"].values()]


def identity(stream):
    properties = stream.get("properties", {})
    return [properties.get(key) for key in
            ("object.serial", "application.process.id", "application.process.binary")]


def ours(stream):
    return stream.get("properties", {}).get("application.id") == APP_ID


def save_state(state):
    RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = STATE.with_suffix(".tmp")
    with temporary.open("w") as handle:
        os.chmod(temporary, 0o600)
        json.dump(state, handle)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(STATE)


def load_state():
    return json.loads(STATE.read_text()) if STATE.exists() else None


def restore(state):
    """Only undo owned routing and unchanged unity settings, never other outputs."""
    if not state:
        return
    sinks = listing("sinks")
    available = {item["name"]: item for item in sinks}
    output = available.get(state["output"])
    virtual = available.get(SINK)
    if virtual and str(virtual.get("owner_module")) != str(state.get("module")):
        raise RuntimeError("EarTrumpet sink ownership changed; refusing to unload it")
    if not output:
        output = next((s for s in sinks if s["name"] != SINK), None)
    if not output:
        raise RuntimeError("No physical output available for audio restoration")
    if pactl("get-default-sink") == SINK:
        pactl("set-default-sink", output["name"])
    for stream in listing("sink-inputs"):
        if ours(stream):
            continue
        old = state.get("streams", {}).get(str(stream["index"]))
        if virtual and stream["sink"] == virtual["index"]:
            pactl("move-sink-input", stream["index"], output["name"], check=False)
        if old and old["identity"] == identity(stream) and all(v == UNITY for v in volumes(stream)):
            pactl("set-sink-input-volume", stream["index"], *old["volume"], check=False)
    original = state.get("output_volume")
    if (original and output["name"] == state["output"]
            and all(v == UNITY for v in volumes(output))):
        pactl("set-sink-volume", output["name"], *original)
    if virtual:
        pactl("unload-module", state["module"])
    STATE.unlink(missing_ok=True)


def route_streams(state):
    sinks = {s["name"]: s for s in listing("sinks")}
    if state["output"] not in sinks or SINK not in sinks:
        raise RuntimeError("Output disconnected; restoring audio before retry")
    output, virtual = sinks[state["output"]], sinks[SINK]
    # Amplification after the limiter would defeat its protection. Lower levels remain user-controlled.
    if any(v > UNITY for v in volumes(output)):
        pactl("set-sink-volume", output["name"], "100%")
    if volumes(virtual) != [UNITY] * len(volumes(virtual)):
        # Desktop volume keys target the virtual default output. Transfer that
        # relative adjustment to hardware, then restore pre-DSP unity gain.
        adjusted = [min(UNITY, round(a * b / UNITY))
                    for a, b in zip(volumes(output), volumes(virtual))]
        pactl("set-sink-volume", output["name"], *adjusted)
        pactl("set-sink-volume", SINK, "100%")
    for stream in listing("sink-inputs"):
        if ours(stream):
            if stream["sink"] != output["index"]:
                raise RuntimeError("Processed audio is not on hardware; refusing a feedback route")
            if any(v > UNITY for v in volumes(stream)):
                pactl("set-sink-input-volume", stream["index"], "100%")
            continue
        if stream["sink"] not in (output["index"], virtual["index"]):
            continue
        key = str(stream["index"])
        previous = state["streams"].get(key)
        if not previous or previous["identity"] != identity(stream):
            state["streams"][key] = {"identity": identity(stream), "volume": volumes(stream)}
            save_state(state)  # Receipt precedes every change.
            pactl("set-sink-input-volume", key, "100%", check=False)
        if stream["sink"] == output["index"]:
            pactl("move-sink-input", key, SINK, check=False)


def stop_children(children):
    for process in children:
        if process.poll() is None:
            process.terminate()
    for process in children:
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)


def daemon():
    RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (RUNTIME / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        restore(load_state())
        stop = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
        children = []
        state = None
        try:
            output_name = pactl("get-default-sink")
            output = next((s for s in listing("sinks") if s["name"] == output_name), None)
            if not output or output_name == SINK:
                raise RuntimeError("No valid default audio output")
            if any(s["name"] == SINK for s in listing("sinks")):
                raise RuntimeError("Unowned EarTrumpet sink already exists")
            state = {"output": output_name, "output_volume": volumes(output),
                     "module": None, "streams": {}, "started": time.time(), "ready": False}
            save_state(state)
            state["module"] = int(pactl(
                "load-module", "module-null-sink", f"sink_name={SINK}",
                "rate=48000", "channels=2", "channel_map=front-left,front-right",
                "sink_properties=device.description=EarTrumpet_Automatic_Leveling"))
            save_state(state)
            virtual = next(s for s in listing("sinks") if s["name"] == SINK)
            state["module"] = virtual["owner_module"]
            save_state(state)
            pactl("set-sink-volume", SINK, "100%")
            capture = subprocess.Popen([
                "parec", f"--device={virtual['monitor_source']}", "--format=float32le",
                "--rate=48000", "--channels=2", "--raw", "--latency-msec=20",
                "--process-time-msec=10", "--volume=65536",
                "--client-name=EarTrumpet capture",
                "--property=node.dont-reconnect=true",
                f"--property=target.object={SINK}",
            ], stdout=subprocess.PIPE)
            children.append(capture)
            engine = subprocess.Popen([str(ENGINE), "--process-audio"],
                                      stdin=capture.stdout, stdout=subprocess.PIPE)
            children.append(engine)
            capture.stdout.close()
            playback = subprocess.Popen([
                "pacat", "--playback", f"--device={output_name}", "--format=float32le",
                "--rate=48000", "--channels=2", "--raw", "--latency-msec=20",
                "--process-time-msec=10", "--volume=65536",
                "--client-name=EarTrumpet Leveler", "--stream-name=EarTrumpet processed output",
                f"--property=application.id={APP_ID}",
                "--property=node.dont-reconnect=true",
                f"--property=target.object={output_name}",
            ], stdin=engine.stdout)
            children.append(playback)
            engine.stdout.close()
            state["children"] = [p.pid for p in children]
            for _ in range(40):
                if any(p.poll() is not None for p in children):
                    raise RuntimeError("Audio pipeline exited during startup")
                if any(ours(s) for s in listing("sink-inputs")):
                    break
                if stop.wait(0.05):
                    return
            else:
                raise RuntimeError("Processed playback stream did not become available")
            if any(v > UNITY for v in volumes(output)):
                pactl("set-sink-volume", output_name, "100%")
            route_streams(state)
            pactl("set-default-sink", SINK)
            if stop.wait(0.15):
                return
            route_streams(state)
            state["ready"] = True
            save_state(state)
            print("EarTrumpet leveling active: -18 dBFS RMS, -1 dBFS peak ceiling", flush=True)
            while not stop.wait(0.5):
                if any(p.poll() is not None for p in children):
                    raise RuntimeError("Audio pipeline failed; restoring original output")
                if pactl("get-default-sink") != SINK:
                    raise RuntimeError("Default output changed; following the new output")
                route_streams(state)
        finally:
            # Restore while the pipeline is still alive, minimizing an audible gap.
            try:
                restore(state)
            finally:
                stop_children(children)


def recover():
    RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (RUNTIME / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        restore(load_state())


def service(enabled):
    if enabled:
        command("systemctl", "--user", "reset-failed", SERVICE, check=False)
    command("systemctl", "--user", "enable" if enabled else "disable", "--now", SERVICE)


def status():
    state = load_state()
    running = command("systemctl", "--user", "is-active", SERVICE, check=False) == "active"
    return {"active": running and bool(state and state.get("ready")), "state": state}


def install():
    for executable in ("pactl", "parec", "pacat", "systemctl"):
        if not shutil.which(executable):
            raise RuntimeError(f"Required existing audio tool missing: {executable}")
    home = Path.home()
    destination = home / ".local/lib/eartrumpet-linux"
    destination.mkdir(parents=True, exist_ok=True)
    # Stop an older installation before replacing its binary/controller.
    command("systemctl", "--user", "stop", SERVICE, check=False)
    binary = destination / "eartrumpet-linux"
    script = destination / "eartrumpet.py"
    for source, target in ((ENGINE, binary), (Path(__file__), script)):
        if source.resolve() != target.resolve():
            temporary = target.with_suffix(".new")
            shutil.copy2(source, temporary)
            temporary.replace(target)
    binary.chmod(0o755)
    launcher = home / ".local/bin/eartrumpet-linux"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    if launcher.exists() and (not launcher.is_symlink() or launcher.resolve() != binary):
        raise RuntimeError(f"Refusing to replace unrelated launcher: {launcher}")
    if not launcher.is_symlink():
        launcher.symlink_to(binary)
    unit_dir = home / ".config/systemd/user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    quoted_binary = str(binary).replace("%", "%%").replace('"', '\\"')
    (unit_dir / SERVICE).write_text(
        "[Unit]\nDescription=EarTrumpet automatic audio leveling\n"
        "After=pipewire-pulse.service\nStartLimitIntervalSec=60\nStartLimitBurst=5\n\n"
        f'[Service]\nExecStart="{quoted_binary}" --daemon\n'
        f'ExecStopPost="{quoted_binary}" --restore\n'
        "Restart=on-failure\nRestartSec=3\nTimeoutStopSec=15\n"
        "KillMode=control-group\nUMask=0077\n\n[Install]\nWantedBy=default.target\n")
    desktop = (
        "[Desktop Entry]\nType=Application\nName=EarTrumpet\n"
        "Comment=Sound controller with automatic system-wide volume leveling\n"
        f'Exec="{binary}"\nIcon=multimedia-volume-control\nTerminal=false\n'
        "Categories=AudioVideo;Audio;Mixer;\n")
    applications = home / ".local/share/applications"
    applications.mkdir(parents=True, exist_ok=True)
    (applications / "eartrumpet-linux.desktop").write_text(desktop)
    autostart = home / ".config/autostart"
    autostart.mkdir(parents=True, exist_ok=True)
    (autostart / "eartrumpet-linux.desktop").write_text(
        desktop.replace(f'Exec="{binary}"', f'Exec="{binary}" --background')
        + "X-GNOME-Autostart-enabled=true\n")
    command("systemctl", "--user", "daemon-reload")
    service(True)
    print("EarTrumpet installed; automatic leveling and login startup enabled.")


def gui(background=False, verify=False):
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gio, GLib, Gtk

    class Controller(Gtk.Application):
        def __init__(self):
            super().__init__(application_id="dev.eartrumpet.Controller",
                             flags=Gio.ApplicationFlags.FLAGS_NONE)
            self.window = None
            self.rows = {}
            self.updating = False
            self.pending = False
            self.verified = False
            self.executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)

        def do_activate(self):
            if self.window:
                self.window.present()
                return
            self.hold()
            self.window = Gtk.ApplicationWindow(application=self, title="EarTrumpet — Sound Controller")
            self.window.set_default_size(720, 500)
            self.window.connect("delete-event", self.hide_window)
            root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=16)
            self.window.add(root)
            heading = Gtk.Box(spacing=12)
            heading.pack_start(Gtk.Label(label="Automatic volume leveling", xalign=0), True, True, 0)
            self.toggle = Gtk.Switch()
            self.toggle.connect("notify::active", self.toggle_leveling)
            heading.pack_end(self.toggle, False, False, 0)
            root.pack_start(heading, False, False, 0)
            self.message = Gtk.Label(label="Loading audio devices…", xalign=0)
            self.message.set_line_wrap(True)
            root.pack_start(self.message, False, False, 0)
            self.devices = Gtk.ComboBoxText()
            self.devices.connect("changed", self.change_device)
            root.pack_start(self.devices, False, False, 0)
            root.pack_start(Gtk.Label(label="Laptop output volume", xalign=0), False, False, 0)
            self.master = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
            self.master.set_digits(0)
            self.master.connect("value-changed", self.master_volume)
            root.pack_start(self.master, False, False, 0)
            self.output_name = None
            self.master_mute = Gtk.ToggleButton(label="Mute output")
            self.master_mute.connect("toggled", self.mute_output)
            root.pack_start(self.master_mute, False, False, 0)
            root.pack_start(Gtk.Separator(), False, False, 0)
            root.pack_start(Gtk.Label(label="Applications", xalign=0), False, False, 0)
            scroll = Gtk.ScrolledWindow()
            self.applications = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            scroll.add(self.applications)
            root.pack_start(scroll, True, True, 0)
            self.tray = self.create_tray(Gtk)
            self.window.show_all()
            if background and self.tray:
                self.window.hide()
            GLib.timeout_add(1000, self.refresh)
            self.refresh()
            if verify:
                GLib.timeout_add_seconds(8, self.verify_timeout)

        def verify_timeout(self):
            if not self.verified:
                print("EarTrumpet UI failed to render audio state", file=sys.stderr, flush=True)
                self.quit()
            return False

        def create_tray(self, gtk):
            try:
                gi.require_version("AyatanaAppIndicator3", "0.1")
                from gi.repository import AyatanaAppIndicator3 as Indicator
            except (ValueError, ImportError):
                try:
                    gi.require_version("AppIndicator3", "0.1")
                    from gi.repository import AppIndicator3 as Indicator
                except (ValueError, ImportError):
                    return None
            tray = Indicator.Indicator.new(
                "eartrumpet-linux", "multimedia-volume-control", Indicator.IndicatorCategory.HARDWARE)
            tray.set_status(Indicator.IndicatorStatus.ACTIVE)
            menu = gtk.Menu()
            for title, callback in (
                    ("Open EarTrumpet", lambda *_: self.window.present()),
                    ("Pause leveling", lambda *_: self.work(lambda: service(False))),
                    ("Enable leveling", lambda *_: self.work(lambda: service(True))),
                    ("Quit controller (leveling stays active)", lambda *_: self.quit())):
                item = gtk.MenuItem(label=title)
                item.connect("activate", callback)
                menu.append(item)
            menu.show_all()
            tray.set_menu(menu)
            return tray

        def hide_window(self, *_):
            if self.tray:
                self.window.hide()
                return True
            self.quit()
            return False

        def work(self, function):
            def completed(future):
                try:
                    future.result()
                except Exception as error:
                    GLib.idle_add(self.message.set_text, str(error))
                GLib.idle_add(self.refresh)
            self.executor.submit(function).add_done_callback(completed)

        def toggle_leveling(self, switch, _):
            if not self.updating:
                enabled = switch.get_active()
                self.work(lambda: service(enabled))

        def change_device(self, combo):
            if self.updating or not combo.get_active_id():
                return
            selected = combo.get_active_id()
            def apply():
                was_active = status()["active"]
                if was_active:
                    service(False)
                pactl("set-default-sink", selected)
                if was_active:
                    service(True)
            self.work(apply)

        def master_volume(self, scale):
            if not self.updating and self.output_name:
                name, value = self.output_name, f"{round(scale.get_value())}%"
                self.work(lambda: pactl("set-sink-volume", name, value))

        def mute_output(self, button):
            if not self.updating and self.output_name:
                name, muted = self.output_name, str(int(button.get_active()))
                def apply():
                    pactl("set-sink-mute", name, muted)
                    if status()["active"]:
                        pactl("set-sink-mute", SINK, "0")
                self.work(apply)

        def refresh(self):
            if self.pending:
                return True
            self.pending = True
            def fetch():
                return status(), listing("sinks"), listing("sink-inputs"), pactl("get-default-sink")
            def completed(future):
                try:
                    result = future.result()
                    GLib.idle_add(self.render, result)
                except Exception as error:
                    GLib.idle_add(self.fetch_failed, str(error))
            self.executor.submit(fetch).add_done_callback(completed)
            return True

        def fetch_failed(self, message):
            self.pending = False
            self.message.set_text(message)

        def render(self, snapshot):
            self.pending = False
            state, sinks, streams, default = snapshot
            self.updating = True
            try:
                self.toggle.set_active(state["active"])
                self.message.set_text(
                    "Leveling all default-output audio · bounded auto gain · peak protection"
                    if state["active"] else "Leveling paused — normal direct audio output")
                selected = state["state"]["output"] if state["active"] else default
                self.output_name = selected
                self.devices.remove_all()
                for sink in sinks:
                    if sink["name"] != SINK:
                        self.devices.append(sink["name"], sink.get("description", sink["name"]))
                    if sink["name"] == selected:
                        values = volumes(sink)
                        if not self.master.has_grab():
                            self.master.set_value(sum(values) / len(values) / UNITY * 100)
                        virtual_muted = any(s["name"] == SINK and s["mute"] for s in sinks)
                        self.master_mute.set_active(sink["mute"] or virtual_muted)
                self.devices.set_active_id(selected)
                current = set()
                for stream in streams:
                    if ours(stream):
                        continue
                    key = (stream["index"], tuple(identity(stream)))
                    current.add(key)
                    if key not in self.rows:
                        row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
                        label = Gtk.Label(xalign=0)
                        row.pack_start(label, False, False, 0)
                        controls = Gtk.Box(spacing=10)
                        slider = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 150, 1)
                        slider.set_digits(0)
                        index = stream["index"]
                        slider.connect("value-changed", self.stream_volume, index)
                        controls.pack_start(slider, True, True, 0)
                        mute = Gtk.ToggleButton(label="Mute")
                        mute.connect("toggled", self.stream_mute, index)
                        controls.pack_end(mute, False, False, 0)
                        row.pack_start(controls, False, False, 0)
                        self.applications.pack_start(row, False, False, 0)
                        self.rows[key] = (row, label, slider, mute)
                        row.show_all()
                    row, label, slider, mute = self.rows[key]
                    properties = stream.get("properties", {})
                    label.set_text(f"{properties.get('application.name', 'Audio')} — "
                                   f"{properties.get('media.name', '')}")
                    values = volumes(stream)
                    if not slider.has_grab():
                        slider.set_value(sum(values) / len(values) / UNITY * 100)
                    mute.set_active(stream["mute"])
                for key in set(self.rows) - current:
                    self.applications.remove(self.rows.pop(key)[0])
            finally:
                self.updating = False
            if verify:
                self.verified = True
                print(json.dumps({"ui_rendered": True, "active": state["active"],
                                  "application_rows": len(current), "tray": bool(self.tray),
                                  "output": self.output_name}), flush=True)
                self.quit()
            return False

        def stream_volume(self, scale, index):
            if not self.updating:
                value = f"{round(scale.get_value())}%"
                self.work(lambda: pactl("set-sink-input-volume", index, value))

        def stream_mute(self, button, index):
            if not self.updating:
                muted = str(int(button.get_active()))
                self.work(lambda: pactl("set-sink-input-mute", index, muted))

    controller = Controller()
    result = controller.run(["eartrumpet-linux"])
    controller.executor.shutdown(wait=True)
    return 1 if verify and not controller.verified else result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    for flag in ("daemon", "restore", "install", "enable", "disable", "status", "background", "verify-ui"):
        group.add_argument(f"--{flag}", action="store_true")
    args = parser.parse_args()
    try:
        if args.daemon:
            daemon()
        elif args.restore:
            recover()
        elif args.install:
            install()
        elif args.enable:
            service(True)
        elif args.disable:
            service(False)
        elif args.status:
            print(json.dumps(status(), indent=2))
        else:
            return gui(args.background, args.verify_ui)
    except Exception as error:
        print(f"EarTrumpet: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
