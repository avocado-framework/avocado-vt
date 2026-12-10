#!/usr/bin/env python
"""
Regression tests for the ARP fallback in libvirt_vm.VM._get_address.

These are isolated unit tests: no guest is started, no libvirt connection is
opened and no command is run on the host. A ``libvirt_vm.VM`` object with an
``ip_sniffing.AddrCache`` is built, and the ``virt_vm.BaseVM._get_address`` and
``utils_net.verify_ip_address_ownership`` code paths run unmodified on top of
fake ``/proc/net/arp`` content, read either locally or through a fake remote
ShellSession. Any attempt to run a host command fails the test.
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

import aexpect

# simple magic for using scripts within a source tree
basedir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.isdir(os.path.join(basedir, "virttest")):
    sys.path.append(basedir)

from virttest import ip_sniffing, libvirt_vm, utils_net, utils_params, virt_vm

# Dummy values: locally administered MAC and a TEST-NET-1 (RFC 5737) address.
MAC = "52:54:00:12:34:56"
IP = "192.0.2.10"
ARP_HEADER = (
    "IP address       HW type     Flags       HW address            Mask     Device\n"
)
ARP_WITH_MAC = ARP_HEADER + "%s    0x1         0x2         %s     *        virbr0\n" % (
    IP,
    MAC,
)
ARP_WITHOUT_MAC = ARP_HEADER
ARP_REPLY = "Unicast reply from %s [%s]" % (IP, MAC)


class FakeSession(object):
    """
    Remote ShellSession stand-in.

    ``arp_outputs`` is consumed one item per ``cat /proc/net/arp``; the last
    item is repeated. An item that is an Exception instance is raised.
    Set arping_reply to simulate a successful probe; if it is an Exception
    instance it is raised by the probe command instead.
    """

    def __init__(self, arp_outputs, arping_reply=""):
        self.arping_reply = arping_reply
        self.arp_outputs = list(arp_outputs)
        self.calls = []

    def cmd_output(self, cmd, timeout=None, **kwargs):
        self.calls.append((cmd, timeout, kwargs))
        if cmd == "which arping":
            return "arping"
        if cmd.startswith("arping -f "):
            if isinstance(self.arping_reply, Exception):
                raise self.arping_reply
            return self.arping_reply
        if "cat /proc/net/arp" not in cmd:
            return ""
        item = (
            self.arp_outputs.pop(0)
            if len(self.arp_outputs) > 1
            else self.arp_outputs[0]
        )
        if isinstance(item, Exception):
            raise item
        return item

    def arp_calls(self):
        return [c for c in self.calls if "cat /proc/net/arp" in c[0]]


class LibvirtVMGetAddressTest(unittest.TestCase):
    PARAMS = {
        "vm_type": "libvirt",
        "driver_type": "libvirt",
        "nics": "nic1",
        "nettype": "bridge",
        "netdst": "virbr0",
        "mac_nic1": MAC,
        # Make a failed ownership check raise VMAddressVerificationError.
        "pci_assignable_nic1": "no",
    }

    def setUp(self):
        # Patch the objects the code under test really uses instead of
        # resolving dotted names, which depends on what other tests imported.
        for obj, name, value in (
            (libvirt_vm.virsh, "driver", "qemu"),
            (libvirt_vm, "normalize_connect_uri", "qemu:///system"),
            # The ownership check looks for the arping binary on the host even
            # when it runs through a remote session; do not require it here.
            (utils_net.utils_path, "find_command", "arping"),
            # Do not let VirtNet write the address pool database.
            (utils_net.VirtNet, "update_db", None),
        ):
            patcher = mock.patch.object(obj, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # VirtNet opens (and locks) the address pool database when it is
        # created: point it to a private temporary directory. The database
        # path is the default value of VirtNet.__init__'s only optional
        # argument, so replacing it works for any virttest version.
        db_dir = tempfile.TemporaryDirectory()
        self.addCleanup(db_dir.cleanup)
        patcher = mock.patch.object(
            utils_net.VirtNet.__init__,
            "__defaults__",
            (os.path.join(db_dir.name, "address_pool"),),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        # Isolation guard: nothing may run a command on the host.
        for func in ("getoutput", "run", "system_output"):
            patcher = mock.patch.object(
                utils_net.process,
                func,
                side_effect=AssertionError("host command run by %s()" % func),
            )
            patcher.start()
            self.addCleanup(patcher.stop)
        self.vm = libvirt_vm.VM(
            "vm1",
            utils_params.Params(dict(self.PARAMS)),
            tempfile.gettempdir(),
            ip_sniffing.AddrCache(),
        )
        # The guest confirms ARP candidates over its serial console: by
        # default it reports MAC -> IP; tests change guest_map or serial_login.
        self.guest_map = {MAC: IP}
        self.serial_session = mock.Mock()
        patcher = mock.patch.object(
            self.vm, "serial_login", return_value=self.serial_session
        )
        self.serial_login = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(
            utils_net, "get_guest_address_map", side_effect=lambda s: self.guest_map
        )
        self.get_guest_address_map = patcher.start()
        self.addCleanup(patcher.stop)

    def _timeout_error(self):
        return aexpect.ShellTimeoutError("cat /proc/net/arp", "")

    def test_cache_hit_does_not_read_arp(self):
        self.vm.address_cache[MAC] = IP
        session = FakeSession([ARP_WITH_MAC])
        self.assertEqual(self.vm._get_address(session=session, timeout=5), IP)
        # Only the base ownership check read the table, no fallback.
        self.assertEqual(len(session.arp_calls()), 1)

    def test_remote_cache_miss_forwards_session_and_timeout(self):
        session = FakeSession([ARP_WITH_MAC], ARP_REPLY)
        self.assertEqual(self.vm._get_address(session=session, timeout=7.0), IP)
        self.assertIsNone(self.vm.address_cache[MAC])
        arp_calls = session.arp_calls()
        self.assertEqual(len(arp_calls), 1)
        for _, timeout, kwargs in arp_calls:
            self.assertEqual(timeout, 7.0)
            self.assertTrue(kwargs.get("safe"))

    def test_local_cache_miss_found_in_arp(self):
        utils_net.process.getoutput.side_effect = ["", ARP_REPLY]
        arp = mock.mock_open(read_data=ARP_WITH_MAC)
        with mock.patch("virttest.utils_net.open", arp, create=True):
            self.assertEqual(self.vm._get_address(), IP)
        self.assertIsNone(self.vm.address_cache[MAC])
        arp.assert_called_with("/proc/net/arp", "r")

    def test_mac_not_in_arp_keeps_missing_error(self):
        session = FakeSession([ARP_WITHOUT_MAC])
        with self.assertRaises(virt_vm.VMIPAddressMissingError):
            self.vm._get_address(session=session, timeout=5)
        self.assertIsNone(self.vm.address_cache[MAC])

    def test_ipv6_exception_preserved(self):
        session = FakeSession([ARP_WITH_MAC])
        with self.assertRaises(virt_vm.VMIPAddressMissingError) as ctx:
            self.vm._get_address(ip_version="ipv6", session=session, timeout=5)
        self.assertEqual(ctx.exception.ip_version, "ipv6")
        self.assertEqual(ctx.exception.mac, MAC)
        # ARP is IPv4 only: the fallback must not run nor touch the cache.
        self.assertEqual(session.arp_calls(), [])
        self.assertIsNone(self.vm.address_cache[MAC])

    def test_verification_failure_drops_cache_entry(self):
        # Even on macvtap, a persistent ARP entry alone is insufficient.
        self.vm.virtnet[0].nettype = "macvtap"
        session = FakeSession([ARP_WITH_MAC])
        with self.assertRaises(virt_vm.VMAddressVerificationError):
            self.vm._get_address(session=session, timeout=0.5)
        self.assertIsNone(self.vm.address_cache[MAC])

    def test_stale_entry_is_not_reused_by_next_lookup(self):
        session = FakeSession([ARP_WITH_MAC, ARP_WITHOUT_MAC])
        with self.assertRaises(virt_vm.VMAddressVerificationError):
            self.vm._get_address(session=session, timeout=0.5)
        # Entry was dropped: the next attempt falls back to ARP again instead
        # of failing verification on a cached, unverified address.
        with self.assertRaises(virt_vm.VMIPAddressMissingError):
            self.vm._get_address(session=session, timeout=0.5)

    def test_remote_arp_timeout_becomes_missing_error(self):
        session = FakeSession([self._timeout_error()])
        with self.assertRaises(virt_vm.VMIPAddressMissingError):
            self.vm._get_address(session=session, timeout=5)
        self.assertIsNone(self.vm.address_cache[MAC])

    def test_remote_verification_timeout_becomes_missing_error(self):
        # The timeout is raised by the forced "arping -f" probe itself.
        session = FakeSession(
            [ARP_WITH_MAC], aexpect.ShellTimeoutError("arping -f", "")
        )
        with self.assertRaises(virt_vm.VMIPAddressMissingError):
            self.vm._get_address(session=session, timeout=5)
        self.assertTrue(any(c[0].startswith("arping -f ") for c in session.calls))
        # The unverified entry added by this attempt must not stay cached.
        self.assertIsNone(self.vm.address_cache[MAC])

    def test_invalid_arp_output_is_retryable(self):
        with self.assertRaises(virt_vm.VMIPAddressMissingError):
            self.vm.get_address(session=FakeSession(["malformed"]))

    def test_verification_timeout_preserves_new_lease(self):
        self._check_lease_after_timeout("192.0.2.20")

    def test_verification_timeout_preserves_matching_lease(self):
        self._check_lease_after_timeout(IP)

    def _check_lease_after_timeout(self, new_ip):
        def timeout(*args, **kwargs):
            self.vm.address_cache[MAC] = new_ip
            raise self._timeout_error()

        with mock.patch.object(utils_net, "verify_ip_address_ownership", timeout):
            with self.assertRaises(virt_vm.VMIPAddressMissingError):
                self.vm.get_address(session=FakeSession([ARP_WITH_MAC]))
        self.assertEqual(self.vm.address_cache[MAC], new_ip)

    def test_remote_arp_timeout_is_retried(self):
        session = FakeSession([self._timeout_error(), ARP_WITH_MAC], ARP_REPLY)

        def get_address(index=0, ip_version="ipv4"):
            return self.vm._get_address(index, ip_version, session=session, timeout=5)

        with mock.patch.object(self.vm, "get_address", side_effect=get_address):
            ipaddr = self.vm.wait_for_get_address(0, timeout=10, interval=0.1)
        self.assertEqual(ipaddr, IP)
        # first read timed out; the retry read the table and verified it
        self.assertGreaterEqual(len(session.arp_calls()), 2)

    def _lookup_with_lease_during_verification(self, newer_ip, results):
        """
        Run a lookup where the sniffer stores ``newer_ip`` while the first
        (ARP) candidate is being verified. ``results`` holds one verification
        result per call. Return the checked addresses and the lookup result.
        """
        checked = []

        def verify(ip_addr, *args, **kwargs):
            checked.append(ip_addr)
            if len(checked) == 1:
                self.vm.address_cache[MAC] = newer_ip
            return results[len(checked) - 1]

        with mock.patch.object(utils_net, "verify_ip_address_ownership", verify):
            session = FakeSession([ARP_WITH_MAC])
            try:
                return checked, self.vm._get_address(session=session, timeout=5)
            except virt_vm.VMAddressVerificationError:
                return checked, None

    def test_newer_lease_during_verification_is_revalidated(self):
        newer_ip = "192.0.2.30"
        checked, ipaddr = self._lookup_with_lease_during_verification(
            newer_ip, [True, True]
        )
        self.assertEqual(checked, [IP, newer_ip])
        self.assertEqual(ipaddr, newer_ip)

    def test_same_lease_during_verification_is_not_rechecked(self):
        checked, ipaddr = self._lookup_with_lease_during_verification(IP, [True])
        self.assertEqual(checked, [IP])
        self.assertEqual(ipaddr, IP)

    def test_newer_lease_failing_verification_raises(self):
        newer_ip = "192.0.2.30"
        checked, ipaddr = self._lookup_with_lease_during_verification(
            newer_ip, [True, False]
        )
        self.assertEqual(checked, [IP, newer_ip])
        self.assertIsNone(ipaddr)

    def test_guest_ip_change_is_followed_on_next_lookup(self):
        new_ip = "192.0.2.20"
        arp_new_ip = (
            ARP_HEADER
            + "%s    0x1         0x2         %s     *        virbr0\n"
            % (
                new_ip,
                MAC,
            )
        )
        session = FakeSession([ARP_WITH_MAC, arp_new_ip])
        with mock.patch.object(
            utils_net, "verify_ip_address_ownership", return_value=True
        ):
            self.assertEqual(self.vm._get_address(session=session, timeout=5), IP)
            # The first address was not cached, so the guest's new IP is used.
            self.guest_map = {MAC: new_ip}
            self.assertEqual(self.vm._get_address(session=session, timeout=5), new_ip)

    def test_failed_lease_published_before_fallback_is_evicted(self):
        lease = "192.0.2.30"
        # Without pci_assignable=no an unverified cached lease is returned.
        self.vm.params["pci_assignable_nic1"] = "yes"
        original_parse_arp = utils_net.parse_arp

        def parse_arp_with_lease(*args, **kwargs):
            self.vm.address_cache[MAC] = lease
            return original_parse_arp(*args, **kwargs)

        session = FakeSession([ARP_WITH_MAC])
        with mock.patch.object(
            utils_net, "parse_arp", side_effect=parse_arp_with_lease
        ), mock.patch.object(
            utils_net, "verify_ip_address_ownership", return_value=False
        ):
            self.assertEqual(self.vm._get_address(session=session, timeout=5), lease)
        # Same as a plain cache hit: the failed lease must not stay cached.
        self.assertIsNone(self.vm.address_cache[MAC])

    def test_arp_candidate_is_confirmed_over_serial(self):
        session = FakeSession([ARP_WITH_MAC])
        with mock.patch.object(
            utils_net, "verify_ip_address_ownership", return_value=True
        ):
            self.assertEqual(self.vm._get_address(session=session, timeout=5), IP)
        self.serial_login.assert_called_once_with(5)
        self.get_guest_address_map.assert_called_once_with(self.serial_session)
        self.serial_session.close.assert_called_once_with()
        self.assertIsNone(self.vm.address_cache[MAC])

    def test_lease_published_during_arp_read_skips_serial(self):
        original_parse_arp = utils_net.parse_arp

        def parse_arp_with_lease(*args, **kwargs):
            # The sniffer learns the same address while the ARP table is read.
            self.vm.address_cache[MAC] = IP
            return original_parse_arp(*args, **kwargs)

        # A missing serial console must not reject the sniffer's lease.
        self.serial_login.side_effect = Exception("no serial console")
        session = FakeSession([ARP_WITH_MAC])
        with mock.patch.object(
            utils_net, "parse_arp", side_effect=parse_arp_with_lease
        ), mock.patch.object(
            utils_net, "verify_ip_address_ownership", return_value=True
        ):
            self.assertEqual(self.vm._get_address(session=session, timeout=5), IP)
        self.serial_login.assert_not_called()

    def test_evicted_lease_equal_to_arp_candidate_skips_serial(self):
        original_parse_arp = utils_net.parse_arp

        def parse_arp_with_lease(*args, **kwargs):
            # The sniffer learns the same address while the ARP table is read.
            self.vm.address_cache[MAC] = IP
            return original_parse_arp(*args, **kwargs)

        # An unverified lease is returned (and dropped) with macvtap/SR-IOV.
        self.vm.params["pci_assignable_nic1"] = "yes"
        self.serial_login.side_effect = Exception("no serial console")
        session = FakeSession([ARP_WITH_MAC])
        with mock.patch.object(
            utils_net, "parse_arp", side_effect=parse_arp_with_lease
        ), mock.patch.object(
            utils_net, "verify_ip_address_ownership", return_value=False
        ):
            self.assertEqual(self.vm._get_address(session=session, timeout=5), IP)
        self.assertIsNone(self.vm.address_cache[MAC])
        self.serial_login.assert_not_called()

    def test_lease_removed_before_base_lookup_still_needs_guest(self):
        cache = self.vm.address_cache
        original_parse_arp = utils_net.parse_arp
        original_get = cache.get

        def parse_arp_with_lease(*args, **kwargs):
            # The sniffer learns the address while the ARP table is read...
            cache[MAC] = IP
            return original_parse_arp(*args, **kwargs)

        def get_after_removal(hwaddr):
            # ...and it is gone when the base lookup reads the cache, so the
            # base lookup verifies the ARP candidate, not a lease.
            cache.drop(hwaddr)
            return original_get(hwaddr)

        self.guest_map = {MAC: "192.0.2.99"}
        session = FakeSession([ARP_WITH_MAC], ARP_REPLY)
        with mock.patch.object(
            utils_net, "parse_arp", side_effect=parse_arp_with_lease
        ), mock.patch.object(cache, "get", side_effect=get_after_removal):
            with self.assertRaises(virt_vm.VMIPAddressMissingError):
                self.vm._get_address(session=session, timeout=5)
        self.serial_login.assert_called_once()

    def _lookup_with_lease_during_confirmation(self, lease, guest_ip, results):
        """
        Run a lookup where the sniffer stores ``lease`` while the guest is
        asked to confirm the ARP candidate. The guest reports ``guest_ip`` and
        ``results`` holds one verification result per call. Return the checked
        addresses and the lookup result.
        """
        checked = []

        def verify(ip_addr, *args, **kwargs):
            checked.append(ip_addr)
            return results[len(checked) - 1]

        def serial_login(timeout):
            self.vm.address_cache[MAC] = lease
            return self.serial_session

        self.guest_map = {MAC: guest_ip}
        self.serial_login.side_effect = serial_login
        with mock.patch.object(utils_net, "verify_ip_address_ownership", verify):
            session = FakeSession([ARP_WITH_MAC])
            try:
                return checked, self.vm._get_address(session=session, timeout=5)
            except virt_vm.VMAddressVerificationError:
                return checked, None

    def test_lease_during_failed_confirmation_is_returned(self):
        lease = "192.0.2.30"
        checked, ipaddr = self._lookup_with_lease_during_confirmation(
            lease, "192.0.2.99", [True, True]
        )
        self.assertEqual(checked, [IP, lease])
        self.assertEqual(ipaddr, lease)

    def test_lease_during_successful_confirmation_is_revalidated(self):
        lease = "192.0.2.30"
        checked, ipaddr = self._lookup_with_lease_during_confirmation(
            lease, IP, [True, True]
        )
        self.assertEqual(checked, [IP, lease])
        self.assertEqual(ipaddr, lease)

    def test_lease_failing_verification_after_confirmation_raises(self):
        lease = "192.0.2.30"
        checked, ipaddr = self._lookup_with_lease_during_confirmation(
            lease, "192.0.2.99", [True, False]
        )
        self.assertEqual(checked, [IP, lease])
        self.assertIsNone(ipaddr)

    def test_same_lease_during_failed_confirmation_is_returned(self):
        checked, ipaddr = self._lookup_with_lease_during_confirmation(
            IP, "192.0.2.99", [True]
        )
        self.assertEqual(checked, [IP])
        self.assertEqual(ipaddr, IP)

    def test_serial_login_failure_becomes_missing_error(self):
        self.serial_login.side_effect = Exception("no serial console")
        session = FakeSession([ARP_WITH_MAC])
        with mock.patch.object(
            utils_net, "verify_ip_address_ownership", return_value=True
        ):
            with self.assertRaises(virt_vm.VMIPAddressMissingError):
                self.vm._get_address(session=session, timeout=5)
        self.assertIsNone(self.vm.address_cache[MAC])

    def test_guest_reporting_other_ip_becomes_missing_error(self):
        self.guest_map = {MAC: "192.0.2.99"}
        session = FakeSession([ARP_WITH_MAC])
        with mock.patch.object(
            utils_net, "verify_ip_address_ownership", return_value=True
        ):
            with self.assertRaises(virt_vm.VMIPAddressMissingError):
                self.vm._get_address(session=session, timeout=5)
        self.assertIsNone(self.vm.address_cache[MAC])

    def test_serial_session_is_closed_when_address_map_fails(self):
        self.get_guest_address_map.side_effect = Exception("bad output")
        session = FakeSession([ARP_WITH_MAC])
        with mock.patch.object(
            utils_net, "verify_ip_address_ownership", return_value=True
        ):
            with self.assertRaises(virt_vm.VMIPAddressMissingError):
                self.vm._get_address(session=session, timeout=5)
        self.serial_session.close.assert_called_once_with()

    def test_cache_hit_does_not_use_serial(self):
        self.vm.address_cache[MAC] = IP
        with mock.patch.object(
            utils_net, "verify_ip_address_ownership", return_value=True
        ):
            self.assertEqual(self.vm._get_address(timeout=5), IP)
        self.serial_login.assert_not_called()

    def test_setdefault_keeps_existing_value(self):
        self.vm.address_cache[MAC] = IP
        result = self.vm.address_cache.setdefault(MAC, "192.0.2.99")
        self.assertEqual(result, IP)
        self.assertEqual(self.vm.address_cache[MAC], IP)

    def test_setdefault_fills_missing_entry(self):
        result = self.vm.address_cache.setdefault(MAC, IP)
        self.assertEqual(result, IP)
        self.assertEqual(self.vm.address_cache[MAC], IP)

    def test_drop_with_wrong_expected_ip_is_noop(self):
        self.vm.address_cache[MAC] = "192.0.2.20"
        self.vm.address_cache.drop(MAC, "192.0.2.10")
        self.assertEqual(self.vm.address_cache[MAC], "192.0.2.20")

    def test_drop_with_correct_expected_ip_removes_entry(self):
        self.vm.address_cache[MAC] = IP
        self.vm.address_cache.drop(MAC, IP)
        self.assertIsNone(self.vm.address_cache[MAC])

    def test_sniffer_lease_during_arp_read_is_not_overwritten(self):
        newer_ip = "192.0.2.30"
        original_parse_arp = utils_net.parse_arp

        def parse_arp_with_race(*args, **kwargs):
            self.vm.address_cache[MAC] = newer_ip
            return original_parse_arp(*args, **kwargs)

        session = FakeSession([ARP_WITH_MAC])
        with mock.patch.object(utils_net, "parse_arp", side_effect=parse_arp_with_race):
            with self.assertRaises(virt_vm.VMAddressVerificationError):
                self.vm._get_address(session=session, timeout=5)
        # setdefault must not have overwritten the sniffer's newer_ip with IP
        self.assertEqual(self.vm.address_cache[MAC], newer_ip)

    def test_bridge_device_filters_arp_entries(self):
        arp_wrong_bridge = (
            ARP_HEADER
            + "%s    0x1         0x2         %s     *        virbr1\n" % (IP, MAC)
        )
        session = FakeSession([arp_wrong_bridge])
        with self.assertRaises(virt_vm.VMIPAddressMissingError):
            self.vm._get_address(session=session, timeout=5)
        self.assertIsNone(self.vm.address_cache[MAC])


if __name__ == "__main__":
    unittest.main()
