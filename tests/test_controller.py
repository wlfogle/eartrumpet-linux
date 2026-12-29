import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "eartrumpet", Path(__file__).resolve().parents[1] / "app/eartrumpet.py")
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)


def sink(name, index, volume=65536, owner=None):
    return {"name": name, "index": index, "owner_module": owner,
            "volume": {"left": {"value": volume}, "right": {"value": volume}}}


def stream(index=10, target=1, volume=98304, serial="10", own=False):
    return {"index": index, "sink": target, "volume": {"left": {"value": volume}},
            "properties": {"object.serial": serial,
                           "application.id": app.APP_ID if own else "browser"}}


class ControllerTests(unittest.TestCase):
    def test_actual_pactl_layout(self):
        with patch.object(app, "pactl", return_value='[{"index": 10}]'):
            self.assertEqual(app.listing("sinks"), [{"index": 10}])

    def test_reject_wrong_pactl_layout(self):
        with patch.object(app, "pactl", return_value='{"sinks": []}'):
            with self.assertRaises(RuntimeError):
                app.listing("sinks")

    def test_channel_values(self):
        self.assertEqual(app.volumes(sink("hardware", 1, 98304)), [98304, 98304])

    def test_routing_only_original_output_not_other_devices(self):
        state = {"output": "hardware", "streams": {}}
        sinks = [sink("hardware", 1), sink(app.SINK, 2), sink("other", 3)]
        inputs = [stream(), stream(11, target=3), stream(12, own=True)]
        with patch.object(app, "listing", side_effect=[sinks, inputs]), \
                patch.object(app, "save_state"), patch.object(app, "pactl") as call:
            app.route_streams(state)
        self.assertEqual(set(state["streams"]), {"10"})
        call.assert_any_call("move-sink-input", "10", app.SINK, check=False)

    def test_capture_before_change_and_only_once(self):
        state = {"output": "hardware", "streams": {}}
        events = []
        with patch.object(app, "listing", side_effect=[
                [sink("hardware", 1), sink(app.SINK, 2)], [stream()]]), \
                patch.object(app, "save_state", side_effect=lambda _: events.append("save")), \
                patch.object(app, "pactl", side_effect=lambda *a, **k: events.append(a[0])):
            app.route_streams(state)
        self.assertEqual(events[:2], ["save", "set-sink-input-volume"])
        self.assertEqual(state["streams"]["10"]["volume"], [98304])

    def test_conditional_restore_does_not_overwrite_user_volume(self):
        old = stream(target=2, volume=40000)
        state = {"output": "hardware", "module": 123, "output_volume": [98304, 98304],
                 "streams": {"10": {"identity": app.identity(old), "volume": [98304]}}}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(app, "STATE", Path(directory) / "state.json"), \
                patch.object(app, "listing", side_effect=[
                    [sink("hardware", 1, 50000), sink(app.SINK, 2, owner=123)], [old]]), \
                patch.object(app, "pactl", return_value=app.SINK) as call:
            app.restore(state)
        call.assert_any_call("move-sink-input", 10, "hardware", check=False)
        self.assertFalse(any("volume" in c.args[0] for c in call.call_args_list))

    def test_restore_refuses_foreign_module(self):
        with patch.object(app, "listing", return_value=[
                sink("hardware", 1), sink(app.SINK, 2, owner=999)]):
            with self.assertRaises(RuntimeError):
                app.restore({"output": "hardware", "module": 123})

    def test_restore_unchanged_unity_settings(self):
        old = stream(target=2, volume=65536)
        state = {"output": "hardware", "module": 123, "output_volume": [98304, 98304],
                 "streams": {"10": {"identity": app.identity(old), "volume": [98304]}}}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(app, "STATE", Path(directory) / "state.json"), \
                patch.object(app, "listing", side_effect=[
                    [sink("hardware", 1), sink(app.SINK, 2, owner=123)], [old]]), \
                patch.object(app, "pactl", return_value=app.SINK) as call:
            app.restore(state)
        call.assert_any_call("set-sink-input-volume", 10, 98304, check=False)
        call.assert_any_call("set-sink-volume", "hardware", 98304, 98304)

    def test_stream_id_reuse_not_restored(self):
        old = stream(target=2, volume=65536, serial="different")
        state = {"output": "hardware", "module": 123,
                 "streams": {"10": {"identity": ["old", None, None], "volume": [98304]}}}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(app, "STATE", Path(directory) / "state.json"), \
                patch.object(app, "listing", side_effect=[
                    [sink("hardware", 1), sink(app.SINK, 2, owner=123)], [old]]), \
                patch.object(app, "pactl", return_value="hardware") as call:
            app.restore(state)
        self.assertFalse(any(c.args[0] == "set-sink-input-volume" for c in call.call_args_list))

    def test_atomic_state_round_trip(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(app, "RUNTIME", Path(directory)), \
                patch.object(app, "STATE", Path(directory) / "state.json"):
            app.save_state({"output": "hardware"})
            self.assertEqual(app.load_state(), {"output": "hardware"})
            self.assertEqual(app.STATE.stat().st_mode & 0o777, 0o600)

    def test_desktop_volume_keys_adjust_hardware_not_dsp_gain(self):
        state = {"output": "hardware", "streams": {}}
        with patch.object(app, "listing", side_effect=[
                [sink("hardware", 1, 32768), sink(app.SINK, 2, 58982)], []]), \
                patch.object(app, "pactl") as call:
            app.route_streams(state)
        call.assert_any_call("set-sink-volume", "hardware", 29491, 29491)
        call.assert_any_call("set-sink-volume", app.SINK, "100%")

    def test_feedback_route_fails_closed(self):
        state = {"output": "hardware", "streams": {}}
        with patch.object(app, "listing", side_effect=[
                [sink("hardware", 1), sink(app.SINK, 2)], [stream(target=2, own=True)]]):
            with self.assertRaisesRegex(RuntimeError, "feedback"):
                app.route_streams(state)


if __name__ == "__main__":
    unittest.main()
