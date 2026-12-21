"""Tests for fail_over_move_vip: moving secondary IPs between two VNIs.

No IBM Cloud, no Pacemaker and no root are needed: the VPC API and 'ip a'
are faked. FakeVpc keeps the binding state of each reserved IP so a test can
check where every IP ends up, not only which calls were made.

Usage:
  python3 -m unittest discover -s tests -p "test_*.py" -v

This file must stay valid on Python 3.9: no 'X | Y' type unions, no 'match'.
"""
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from ibm_cloud_fail_over import ibm_cloud_fail_over as lib  # noqa: E402

VPC_URL = "https://us-south.iaas.cloud.ibm.com"
SRC = "vni-src"
TGT = "vni-tgt"
SUBNET = "subnet-1"
ZONE = "us-south-1"
SRC_PRIMARY = "10.240.0.4"
TGT_PRIMARY = "10.240.0.5"
IP_A = "10.240.0.20"
IP_B = "10.240.0.21"
IP_C = "10.240.0.22"


class FakeVpc:
    """Fake VPC API holding VNIs, one subnet's reserved IPs and their bindings."""

    def __init__(self):
        self.calls = []
        self.fail = {}  # (method, path fragment) -> remaining failures
        self.vnis = {
            SRC: {"id": SRC, "subnet": {"id": SUBNET}, "zone": {"name": ZONE},
                  "primary_ip": {"address": SRC_PRIMARY, "id": "rip-src-primary"}},
            TGT: {"id": TGT, "subnet": {"id": SUBNET}, "zone": {"name": ZONE},
                  "primary_ip": {"address": TGT_PRIMARY, "id": "rip-tgt-primary"}},
        }
        self.subnets = {SUBNET: {"id": SUBNET, "zone": {"name": ZONE}}}
        # reserved IP id -> {"address", "target", "auto_delete"}
        self.rips = {
            "rip-src-primary": {"address": SRC_PRIMARY, "target": SRC, "auto_delete": False},
            "rip-tgt-primary": {"address": TGT_PRIMARY, "target": TGT, "auto_delete": False},
            "rip-a": {"address": IP_A, "target": SRC, "auto_delete": True},
            "rip-b": {"address": IP_B, "target": SRC, "auto_delete": True},
            "rip-c": {"address": IP_C, "target": None, "auto_delete": False},
        }
        self.page_size = 100

    def where(self, address):
        for rip in self.rips.values():
            if rip["address"] == address:
                return rip["target"]
        return "deleted"

    def of(self, method):
        return [c for c in self.calls if c[0] == method]

    def _maybe_fail(self, method, path):
        for (m, frag), left in list(self.fail.items()):
            if m == method and frag in path and left > 0:
                self.fail[(m, frag)] = left - 1
                raise lib.ApiException("simulated {} failure".format(method))

    def _page(self, items, key, path):
        start = 0
        if "start=" in path:
            start = int(path.split("start=")[1].split("&")[0])
        page = {key: items[start:start + self.page_size]}
        if start + self.page_size < len(items):
            base = path.split("?")[0]
            page["next"] = {"href": "{}{}?limit={}&start={}".format(
                VPC_URL, base, self.page_size, start + self.page_size)}
        return page

    def request(self, method, path, headers=None, body=None):
        self.calls.append((method, path, body))
        self._maybe_fail(method, path)
        parts = path.split("?")[0].split("/")
        # /v1/virtual_network_interfaces/{id}[/ips[/{rip}]]
        if parts[2] == "virtual_network_interfaces":
            vni_id = parts[3]
            if len(parts) == 4:
                return dict(self.vnis[vni_id])
            if len(parts) == 5 and method == "GET":
                ips = [{"address": r["address"], "id": rid}
                       for rid, r in self.rips.items() if r["target"] == vni_id]
                return self._page(ips, "ips", path)
            rip = self.rips[parts[5]]
            if method == "DELETE":
                assert rip["target"] == vni_id, "unbinding an IP the VNI does not have"
                rip["target"] = None
                if rip["auto_delete"]:
                    del self.rips[parts[5]]
                return {}
            if method == "PUT":
                if rip["target"] is not None:
                    raise lib.ApiException("409 reserved IP is bound")
                rip["target"] = vni_id
                return {}
        # /v1/subnets/{id}[/reserved_ips[/{rip}]]
        if parts[2] == "subnets":
            if len(parts) == 4:
                return dict(self.subnets[parts[3]])
            if len(parts) == 5:
                rips = [{"address": r["address"], "id": rid,
                         **({"target": {"id": r["target"]}} if r["target"] else {})}
                        for rid, r in self.rips.items()]
                return self._page(rips, "reserved_ips", path)
            if method == "PATCH":
                self.rips[parts[5]].update(json.loads(body))
                return {}
        raise AssertionError("unexpected call {} {}".format(method, path))


class Base(unittest.TestCase):

    def setUp(self):
        self.vpc = FakeVpc()
        self.ip_cmds = []

        def fake_run(cmd, *a, **k):
            self.ip_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        for p in (
            mock.patch.object(lib, "run", side_effect=fake_run),
            mock.patch.object(lib, "sleep"),
            mock.patch.object(lib.HAFailOver, "_make_api_request",
                              side_effect=lambda *a, **k: self.vpc.request(*a, **k)),
            mock.patch.object(lib.HAFailOver, "get_token", return_value="Bearer t"),
            mock.patch.object(lib, "v", return_value="0.0.0-test"),
        ):
            p.start()
            self.addCleanup(p.stop)

    def move(self, cmd, ips, **kwargs):
        return lib.fail_over_move_vip(cmd, VPC_URL, SRC, TGT, ips, **kwargs)

    def assert_no_changes(self):
        self.assertEqual([c for c in self.vpc.calls if c[0] != "GET"], [])


class TestSet(Base):

    def test_moves_every_ip_to_target(self):
        result = self.move("SET", "{},{}".format(IP_A, IP_B))
        self.assertEqual(result, [IP_A, IP_B])
        self.assertEqual(self.vpc.where(IP_A), TGT)
        self.assertEqual(self.vpc.where(IP_B), TGT)

    def test_auto_delete_is_turned_off_before_unbind(self):
        self.move("SET", IP_A)
        methods = [c[0] for c in self.vpc.calls if c[0] != "GET"]
        self.assertEqual(methods, ["PATCH", "DELETE", "PUT"])
        self.assertEqual(json.loads(self.vpc.of("PATCH")[0][2]), {"auto_delete": False})
        # FakeVpc deletes an auto_delete IP on unbind, so reaching TGT proves the order.
        self.assertEqual(self.vpc.where(IP_A), TGT)

    def test_repeated_set_is_idempotent(self):
        self.move("SET", IP_A)
        self.vpc.calls.clear()
        self.assertEqual(self.move("SET", IP_A), [IP_A])
        self.assert_no_changes()

    def test_ip_on_neither_vni_is_bound_to_target(self):
        self.assertEqual(self.move("SET", IP_C), [IP_C])
        self.assertEqual(self.vpc.where(IP_C), TGT)
        self.assertEqual(self.vpc.of("DELETE"), [])

    def test_ips_not_listed_stay_on_source(self):
        self.move("SET", IP_A)
        self.assertEqual(self.vpc.where(IP_B), SRC)

    def test_entries_are_normalized_and_deduplicated(self):
        result = self.move("SET", " {} , {}/24,,{} ".format(IP_A, IP_A, IP_B))
        self.assertEqual(result, [IP_A, IP_B])
        self.assertEqual(len(self.vpc.of("PUT")), 2)

    def test_bind_is_retried(self):
        self.vpc.fail[("PUT", "/ips/")] = 2
        self.assertEqual(self.move("SET", IP_A), [IP_A])
        self.assertEqual(len(self.vpc.of("PUT")), 3)
        self.assertEqual(lib.sleep.call_count, 2)

    def test_bind_gives_up_after_retries(self):
        self.vpc.fail[("PUT", "/ips/")] = 99
        with self.assertRaises(lib.ApiException):
            self.move("SET", IP_A)
        self.assertEqual(len(self.vpc.of("PUT")), lib.HAFailOver.BIND_RETRIES)

    def test_pagination_is_followed(self):
        self.vpc.page_size = 1
        self.assertEqual(self.move("SET", "{},{}".format(IP_A, IP_B)), [IP_A, IP_B])
        for _, path, _ in self.vpc.of("GET"):
            self.assertIn("version=", path)

    def test_interface_name_adds_ips_to_the_os(self):
        self.move("SET", "{},{}/24".format(IP_A, IP_B), interface_name="eth0")
        self.assertEqual(self.ip_cmds, [
            ["ip", "a", "add", IP_A + "/32", "dev", "eth0"],
            ["ip", "a", "add", IP_B + "/24", "dev", "eth0"],
        ])

    def test_no_interface_name_leaves_the_os_alone(self):
        self.move("SET", IP_A)
        self.assertEqual(self.ip_cmds, [])


class TestZoneAndSubnetChecks(Base):

    def test_different_zones_are_rejected(self):
        self.vpc.vnis[TGT]["zone"] = {"name": "us-south-2"}
        with self.assertRaisesRegex(lib.ApiException, "same zone"):
            self.move("SET", IP_A)
        self.assert_no_changes()

    def test_zone_falls_back_to_the_subnet(self):
        for vni in self.vpc.vnis.values():
            del vni["zone"]
        self.vpc.vnis[TGT]["subnet"] = {"id": "subnet-2"}
        self.vpc.subnets["subnet-2"] = {"id": "subnet-2", "zone": {"name": "us-south-2"}}
        with self.assertRaisesRegex(lib.ApiException, "same zone"):
            self.move("SET", IP_A)
        self.assert_no_changes()

    def test_unknown_zone_is_rejected(self):
        del self.vpc.vnis[SRC]["zone"]
        del self.vpc.subnets[SUBNET]["zone"]
        with self.assertRaisesRegex(lib.ApiException, "Cannot determine the zone"):
            self.move("SET", IP_A)

    def test_different_subnets_in_the_same_zone_are_rejected(self):
        self.vpc.vnis[TGT]["subnet"] = {"id": "subnet-2"}
        with self.assertRaisesRegex(lib.ApiException, "same subnet"):
            self.move("SET", IP_A)
        self.assert_no_changes()

    def test_same_vni_is_rejected(self):
        with self.assertRaises(lib.ApiException):
            lib.fail_over_move_vip("SET", VPC_URL, SRC, SRC, IP_A)
        self.assertEqual(self.vpc.calls, [])


class TestRejectedIps(Base):

    def test_primary_ip_cannot_move(self):
        with self.assertRaisesRegex(lib.ApiException, "primary"):
            self.move("SET", "{},{}".format(IP_A, SRC_PRIMARY))
        self.assert_no_changes()

    def test_ip_not_in_subnet_is_rejected(self):
        with self.assertRaisesRegex(lib.ApiException, "not a reserved IP"):
            self.move("SET", "10.240.0.99")

    def test_ip_bound_elsewhere_is_rejected(self):
        self.vpc.rips["rip-c"]["target"] = "endpoint-gateway-1"
        with self.assertRaisesRegex(lib.ApiException, "another resource"):
            self.move("SET", IP_C)
        self.assert_no_changes()

    def test_invalid_address_is_rejected(self):
        with self.assertRaises(lib.ApiException):
            self.move("SET", "not-an-ip")

    def test_empty_list_is_rejected(self):
        with self.assertRaises(lib.ApiException):
            self.move("SET", " , ")

    def test_unknown_command_is_rejected(self):
        with self.assertRaises(lib.ApiException):
            self.move("MOVE", IP_A)


class TestGetAndUnset(Base):

    def test_get_reports_ips_on_target_without_changes(self):
        self.assertEqual(self.move("GET", "{},{}".format(IP_A, IP_B)), [])
        self.move("SET", IP_A)
        self.vpc.calls.clear()
        self.assertEqual(self.move("GET", "{},{}".format(IP_A, IP_B)), [IP_A])
        self.assert_no_changes()

    def test_unset_only_removes_from_the_os(self):
        self.assertEqual(self.move("UNSET", IP_A, interface_name="eth0"), [])
        self.assertEqual(self.ip_cmds, [["ip", "a", "del", IP_A + "/32", "dev", "eth0"]])
        self.assertEqual(self.vpc.calls, [])
        self.assertEqual(self.vpc.where(IP_A), SRC)


if __name__ == "__main__":
    unittest.main()
