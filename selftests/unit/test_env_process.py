import re
import sys
from unittest.mock import patch

if sys.version_info[:2] == (2, 6):
    import unittest2 as unittest
else:
    import unittest

from avocado import Test
from avocado.core.exceptions import TestAbortError

from virttest import env_process
from virttest.env_process import QEMU_VERSION_RE
from virttest.test_setup.core import SetupManager
from virttest.utils_params import Params


class Preprocess(Test):
    def test_vm_off_abort_cleans_up_tail_threads(self):
        """Restored sessions can have tail threads before the first VM hook runs."""
        manager = SetupManager()
        abort = TestAbortError("Missing snapshot")
        with (
            patch.object(env_process, "_setup_manager", manager),
            patch.object(env_process, "preprocess_vm_off_hook", side_effect=abort),
            patch.object(env_process, "postprocess_vm_off_hook", None),
            patch("aexpect.kill_tail_threads") as kill_tail_threads,
        ):
            with self.assertRaises(TestAbortError):
                env_process.preprocess(self, Params(), {})
            manager.do_cleanup()
            kill_tail_threads.assert_called_once_with()


class QEMUVersion(Test):
    def test_regex(self):
        versions_expected = {
            "QEMU emulator version 2.9.0(qemu-kvm-rhev-2.9.0-16.el7_4.8)": (
                "2.9.0",
                "qemu-kvm-rhev-2.9.0-16.el7_4.8",
            ),
            "QEMU emulator version 2.10.50 (v2.10.0-594-gf75637badd)": (
                "2.10.50",
                "v2.10.0-594-gf75637badd",
            ),
            "QEMU emulator version 2.7.1(qemu-2.7.1-7.fc25), Copyright (c) "
            "2003-2016 Fabrice Bellard and the QEMU Project developers": (
                "2.7.1",
                "qemu-2.7.1-7.fc25",
            ),
            "QEMU PC emulator version 0.12.1 (qemu-kvm-0.12.1.2-2.503.el6_9.3),"
            " Copyright (c) 2003-2008 Fabrice Bellard": (
                "0.12.1",
                "qemu-kvm-0.12.1.2-2.503.el6_9.3",
            ),
        }
        for version, expected in list(versions_expected.items()):
            match = re.match(QEMU_VERSION_RE, version)
            self.assertEqual(match.groups(), expected)
