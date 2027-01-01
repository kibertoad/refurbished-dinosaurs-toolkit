"""The window's choices, and a run through it where a display is available."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from synthetic import SyntheticDisc, iso_image

from dinorefurb_disc_archiver.profile import BUILTIN_PROFILES, parse_profile

try:
    import tkinter

    from dinorefurb_disc_archiver import gui
except ImportError:  # Python built without Tk
    gui = None  # type: ignore[assignment]


@unittest.skipIf(gui is None, "tkinter is not installed")
class ChoiceTests(unittest.TestCase):
    def test_the_recommendation_is_ticked_and_missing_programs_are_named(self) -> None:
        profile = parse_profile({"profile": 1, "title": "x", "recommendedFormats": ["bincue", "chd"]})
        choices = {c.id: c for c in gui.format_choices(profile, {"chdman": None, "ffmpeg": Path("ffmpeg")})}
        self.assertTrue(choices["bincue"].selected)
        self.assertEqual((choices["chd"].enabled, choices["chd"].selected, choices["chd"].reason), (False, False, "needs chdman"))
        self.assertTrue(choices["iso-flac"].enabled)
        self.assertFalse(choices["iso"].selected)
        self.assertIn("(recommended)", choices["bincue"].label)

    def test_the_reference_preset_ticks_only_its_formats(self) -> None:
        profile = parse_profile({"profile": 1, "title": "x", "recommendedFormats": ["bincue"]})
        choices = {c.id: c for c in gui.format_choices(profile, {}, preset="reference")}
        self.assertEqual({i for i, c in choices.items() if c.selected}, {"bincue-split", "files"})
        self.assertIn("(recommended)", choices["bincue"].label)
        unread = {c.id: c for c in gui.format_choices(profile, {}, raw=False, preset="reference")}
        self.assertEqual({i for i, c in unread.items() if c.selected}, {"files"})

    def test_a_data_track_copy_rules_out_raw_formats(self) -> None:
        choices = {c.id: c for c in gui.format_choices(BUILTIN_PROFILES["mixed-mode"], {}, raw=False)}
        self.assertEqual(choices["bincue"].reason, "needs redumper or cdrdao")
        self.assertFalse(choices["iso-wav"].enabled)
        self.assertTrue(choices["iso"].selected)


@unittest.skipIf(gui is None, "tkinter is not installed")
class DownloadChoiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        patched = {"DISC_ARCHIVER_HOME": self._temp.name, "PATH": ""}
        patched.update({tool.variable: str(Path(self._temp.name) / "none") for tool in gui.tools.TOOLS.values()})
        self.environment = mock.patch.dict(os.environ, patched)
        self.environment.start()

    def tearDown(self) -> None:
        self.environment.stop()
        self._temp.cleanup()

    def test_a_missing_redumper_is_downloaded_for_automatic_and_redumper_only(self) -> None:
        with mock.patch.object(gui.redumper, "can_download", return_value=True):
            self.assertTrue(gui.needs_download("auto"))
            self.assertTrue(gui.needs_download("redumper"))
            self.assertFalse(gui.needs_download("cdrdao"))
            self.assertTrue(gui.will_hold_raw_sectors("auto"))
            self.assertIn("downloads when you start", gui.backend_label(gui.backends.backend_by_id("redumper")))
        with mock.patch.object(gui.redumper, "can_download", return_value=False):
            self.assertFalse(gui.needs_download("auto"))
            self.assertFalse(gui.will_hold_raw_sectors("auto"))


@unittest.skipIf(gui is None or not os.environ.get("DISPLAY"), "no display")
class WindowTests(unittest.TestCase):
    def test_redumper_is_downloaded_only_after_the_person_agrees(self) -> None:
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(
            os.environ, {"DISC_ARCHIVER_HOME": temp, "PATH": "", "DISC_ARCHIVER_REDUMPER": "", "DISC_ARCHIVER_CDRDAO": ""}
        ), mock.patch.object(gui.redumper, "can_download", return_value=True):
            root = tkinter.Tk()
            try:
                window = gui.ArchiverWindow(root)
                window.accepted.set(True)
                window.drive.set("E:")
                window.output.set(str(Path(temp) / "out"))
                jobs = []
                with mock.patch.object(window, "_work", side_effect=jobs.append), mock.patch.object(gui.messagebox, "askyesno", side_effect=[True, False]) as ask:
                    window.start()
                    window.worker.join()  # type: ignore[union-attr]
                    window.start()
                    window.worker.join()  # type: ignore[union-attr]
                self.assertEqual(ask.call_count, 2)
                self.assertTrue(jobs[0]["allow_download"])
                self.assertEqual(jobs[0]["formats"], ["bincue"])
                # Declined, with no cdrdao: only the data track can be read, so the profile's
                # recommendation for that is written instead of the ticked raw formats.
                self.assertFalse(jobs[1]["allow_download"])
                self.assertIsNone(jobs[1]["formats"])
            finally:
                window.close()

    def test_a_reference_copy_stays_chosen_until_another_backend_or_the_recommendation(self) -> None:
        root = tkinter.Tk()
        try:
            window = gui.ArchiverWindow(root)
            window.source_kind.set("image")
            window.use_reference()
            self.assertEqual(window.selected_formats(), ["bincue-split", "files"])
            window.profile_name.set(BUILTIN_PROFILES["mixed-mode"].title)
            window._profile_changed()
            window.source_kind.set("drive")
            self.assertEqual(window.selected_formats(), ["bincue-split", "files"])
            self.assertEqual(window.backend_labels[window.backend.get()], "redumper")
            window.backend.set(next(label for label, i in window.backend_labels.items() if i == "cdrdao"))
            window.backend_chosen()
            self.assertEqual(window.selected_formats(), ["bincue"])
            window.use_reference()
            window.use_recommended()
            self.assertEqual(window.selected_formats(), ["bincue"])
        finally:
            window.close()

    def test_a_redump_dat_is_passed_on_only_when_one_is_given(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = tkinter.Tk()
            try:
                window = gui.ArchiverWindow(root)
                window.accepted.set(True)
                window.source_kind.set("image")
                window.image.set(str(Path(temp) / "Synth.cue"))
                window.output.set(str(Path(temp) / "out"))
                jobs = []
                with mock.patch.object(window, "_work", side_effect=jobs.append):
                    window.start()
                    window.worker.join()  # type: ignore[union-attr]
                    window.dat.set(f"  {Path(temp) / 'redump.zip'} ")
                    window.start()
                    window.worker.join()  # type: ignore[union-attr]
                self.assertNotIn("dat", jobs[0])
                self.assertEqual(jobs[1]["dat"], Path(temp) / "redump.zip")
            finally:
                window.close()

    def test_the_dpm_box_forces_the_measurement_and_the_result_says_it_was_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(gui, "needs_download", return_value=False):
            root = tkinter.Tk()
            try:
                window = gui.ArchiverWindow(root)
                window.accepted.set(True)
                window.drive.set("E:")
                window.output.set(str(Path(temp) / "out"))
                for var in window.format_vars.values():
                    var.set(True)
                jobs = []
                with mock.patch.object(window, "_work", side_effect=jobs.append):
                    window.start()
                    window.worker.join()  # type: ignore[union-attr]
                    window.force_dpm.set(True)
                    window.start()
                    window.worker.join()  # type: ignore[union-attr]
                self.assertEqual([job["dpm_settings"].force_host_load for job in jobs], [False, True])
                manifest = {
                    "outputs": [],
                    "unavailable": [],
                    "profile": {"checks": []},
                    "source": {"dpm": {"trigger": "t", "status": "skipped", "reason": "host CPU averaged 75%"}},
                }
                with mock.patch.object(gui.messagebox, "showinfo") as done:
                    window._finish("done", manifest)
                self.assertIn("DPM: skipped, so the copy has no DPM data: host CPU averaged 75%", done.call_args.args[1])
                window.source_kind.set("image")
                self.assertIn("disabled", window.force_dpm_button.state())
            finally:
                window.close()

    def test_the_copy_starts_only_after_the_notice_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            sheet = SyntheticDisc(iso_image()).write_split(Path(temp) / "source")
            root = tkinter.Tk()
            try:
                window = gui.ArchiverWindow(root)
                self.assertIn("disabled", window.start_button.state())
                window.source_kind.set("image")
                window.image.set(str(sheet))
                window.output.set(str(Path(temp) / "out"))
                window.name.set("Synth")
                with mock.patch.object(gui.messagebox, "showwarning") as warning:
                    window.start()
                    warning.assert_called_once()
                window.accepted.set(True)
                window._update_state()
                self.assertNotIn("disabled", window.start_button.state())
                self.assertEqual(window.selected_formats(), ["bincue"])
                with mock.patch.object(gui.messagebox, "showinfo") as done:
                    window.start()
                    deadline = time.monotonic() + 30
                    while window.result is None and time.monotonic() < deadline:
                        root.update()
                        time.sleep(0.02)
                    done.assert_called_once()
                self.assertEqual(window.result["outputs"][0]["verification"]["status"], "matched")  # type: ignore[index]
                self.assertTrue((Path(temp) / "out" / "bincue" / "Synth.bin").is_file())
            finally:
                window.close()


if __name__ == "__main__":
    unittest.main()
