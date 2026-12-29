"""Explicit opt-in: exercise the real audio server using isolated inaudible sinks."""
import argparse
import array
import concurrent.futures
import json
import math
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import eartrumpet as app


def run(binary):
    modules, children = [], []
    prefix = f"eartrumpet_test_{__import__('os').getpid()}"
    capture_name, output_name = prefix + "_input", prefix + "_output"
    original = app.pactl("get-default-sink")
    try:
        for name in (capture_name, output_name):
            modules.append(app.pactl(
                "load-module", "module-null-sink", f"sink_name={name}",
                "rate=48000", "channels=2", "channel_map=front-left,front-right"))
            app.pactl("set-sink-volume", name, "100%")
        if app.pactl("get-default-sink") != original:
            raise RuntimeError("Test sink changed default output; aborting")
        common = ["--format=float32le", "--rate=48000", "--channels=2", "--raw",
                  "--latency-msec=20", "--process-time-msec=10", "--volume=65536",
                  "--property=node.dont-reconnect=true",
                  "--client-name=EarTrumpet isolated test"]
        capture = subprocess.Popen(
            ["parec", f"--device={capture_name}.monitor", *common], stdout=subprocess.PIPE)
        children.append(capture)
        engine = subprocess.Popen(
            [str(binary), "--process-audio"], stdin=capture.stdout, stdout=subprocess.PIPE)
        children.append(engine)
        capture.stdout.close()
        playback = subprocess.Popen(
            ["pacat", "--playback", f"--device={output_name}", *common], stdin=engine.stdout)
        children.append(playback)
        engine.stdout.close()
        measured = subprocess.Popen(
            ["parec", f"--device={output_name}.monitor", *common], stdout=subprocess.PIPE)
        children.append(measured)
        samples = array.array("f")
        for amplitude in (0.04, 0.8):
            for frame in range(48_000 * 6):
                value = amplitude * math.sin(math.tau * 440 * frame / 48_000)
                samples.extend((value, value))
        if sys.byteorder != "little":
            samples.byteswap()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            result = executor.submit(measured.communicate)
            time.sleep(0.25)
            source = subprocess.Popen(
                ["pacat", "--playback", f"--device={capture_name}", *common],
                stdin=subprocess.PIPE)
            children.append(source)
            source.communicate(samples.tobytes(), timeout=20)
            if source.returncode:
                raise RuntimeError("Test source playback failed")
            time.sleep(0.3)
            measured.terminate()
            data = result.result(timeout=3)[0]
        audio = array.array("f")
        audio.frombytes(data[:len(data) // 4 * 4])
        if sys.byteorder != "little":
            audio.byteswap()
        first = next((i // 2 for i in range(0, len(audio), 2) if abs(audio[i]) > 0.001), None)
        if first is None:
            raise RuntimeError("No processed test signal captured")

        def rms_at(seconds):
            start = (first + round(seconds * 48_000)) * 2
            window = audio[start:start + 48_000 * 2]
            if len(window) != 48_000 * 2:
                raise RuntimeError("Incomplete measurement window")
            return math.sqrt(math.fsum(v * v for v in window) / len(window))

        quiet, loud = rms_at(4.8), rms_at(10.8)
        difference = abs(20 * math.log10(quiet / loud))
        peak = max(abs(v) for v in audio)
        report = {"quiet_rms_dbfs": round(20 * math.log10(quiet), 2),
                  "loud_rms_dbfs": round(20 * math.log10(loud), 2),
                  "difference_db": round(difference, 2),
                  "peak_dbfs": round(20 * math.log10(peak), 2),
                  "no_hardware_playback": True}
        print(json.dumps(report, indent=2))
        assert difference < 1.0, report
        assert peak <= 0.8913, report
        assert -20 < report["quiet_rms_dbfs"] < -16, report
    finally:
        app.stop_children(children)
        if app.pactl("get-default-sink") in (capture_name, output_name):
            app.pactl("set-default-sink", original)
        for module in reversed(modules):
            app.pactl("unload-module", module, check=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    run(parser.parse_args().binary)
