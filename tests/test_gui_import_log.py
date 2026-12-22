"""The Windows app runs the importer inside its own process, once per click.

main.setup_logging() calls logging.basicConfig, which does nothing once the
root logger has a handler. Before 1.5.42 the second import from the same
window therefore logged into the first run's queue, which nothing read any
more, so the Activity panel stayed empty; and "Detailed log" only took effect
on the first run. Each in-process run now starts without handlers and removes
the ones it added.
"""

from __future__ import annotations

import logging
import os
import queue
import sys
import types
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

try:
    import gui
except Exception as exc:  # no Tk on this machine
    gui = None
    _WHY = f"gui unavailable: {exc}"
else:
    _WHY = ""


def _fake_main_module():
    module = types.ModuleType("main")

    def main():
        verbose = "--verbose" in sys.argv
        # What main.setup_logging does: basicConfig onto the current stdout.
        logging.basicConfig(
            level=logging.DEBUG if verbose else logging.INFO,
            format="%(levelname)s - %(message)s",
            handlers=[logging.StreamHandler(sys.stdout)],
        )
        logging.debug("detail line")
        logging.info("imported 3 games")

    module.main = main
    return module


@unittest.skipIf(gui is None, _WHY)
class InProcessImportLogTests(unittest.TestCase):
    def setUp(self):
        self._saved_main = sys.modules.get("main")
        self._saved_argv = sys.argv[:]
        sys.modules["main"] = _fake_main_module()
        root = logging.getLogger()
        self._saved_handlers, self._saved_level = root.handlers[:], root.level
        for handler in self._saved_handlers:
            root.removeHandler(handler)

    def tearDown(self):
        if self._saved_main is None:
            sys.modules.pop("main", None)
        else:
            sys.modules["main"] = self._saved_main
        sys.argv[:] = self._saved_argv
        root = logging.getLogger()
        for handler in root.handlers[:]:
            root.removeHandler(handler)
        for handler in self._saved_handlers:
            root.addHandler(handler)
        root.setLevel(self._saved_level)

    def _run(self, verbose=False):
        log_queue = queue.Queue()
        gui._run_importer_in_process({}, True, verbose, True, log_queue)
        text, done = [], False
        while not log_queue.empty():
            message = log_queue.get_nowait()
            if message[0] == "done":
                done = True
            else:
                text.append(message[1])
        self.assertTrue(done, "the run must always end with done")
        return "".join(text)

    def test_every_run_logs_to_its_own_queue(self):
        self.assertIn("imported 3 games", self._run())
        self.assertIn("imported 3 games", self._run())
        self.assertIn("imported 3 games", self._run())

    def test_detailed_log_applies_after_a_plain_run(self):
        self.assertNotIn("detail line", self._run(verbose=False))
        self.assertIn("detail line", self._run(verbose=True))
        self.assertNotIn("detail line", self._run(verbose=False))

    def test_handlers_from_before_the_run_come_back(self):
        root = logging.getLogger()
        keep = logging.NullHandler()
        root.addHandler(keep)
        root.setLevel(logging.WARNING)
        # A handler the window already had must not swallow the run's log ...
        self.assertIn("imported 3 games", self._run())
        # ... and is back afterwards, without the run's own handler.
        self.assertEqual(root.handlers, [keep])
        self.assertEqual(root.level, logging.WARNING)


if __name__ == "__main__":
    unittest.main()
