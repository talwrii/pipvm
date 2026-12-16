"""The x11-window setting: how it is written, and what the filter command line gets from it."""
import unittest

from pipvm.util import Error
from pipvm.x11_filter import launch


class Classes(unittest.TestCase):
    def test_a_comma_separated_text_becomes_a_list(self):
        self.assertEqual(launch.window_classes("gopro-mpv, other ,,"), ["gopro-mpv", "other"])
        self.assertEqual(launch.window_classes(None), [])
        self.assertEqual(launch.window_classes(""), [])


class Command(unittest.TestCase):
    def test_no_classes_means_the_command_it_always_was(self):
        line = launch.command(":0", 60, "geometry")
        self.assertNotIn("--allow-window-class", line)
        self.assertIn("--allow-geometry", line)

    def test_each_class_is_passed_to_the_filter(self):
        line = launch.command(":0", 60, "geometry", ["gopro-mpv", "x"])
        pairs = [(line[i], line[i + 1]) for i in range(len(line) - 1) if line[i] == "--allow-window-class"]
        self.assertEqual(pairs, [("--allow-window-class", "gopro-mpv"), ("--allow-window-class", "x")])

    def test_classes_need_geometry_to_find_the_window(self):
        with self.assertRaises(Error):
            launch.command(":0", 60, "own-only", ["gopro-mpv"])
        launch.command(":0", 60, "geometry+clipboard", ["gopro-mpv"])


if __name__ == "__main__":
    unittest.main()
