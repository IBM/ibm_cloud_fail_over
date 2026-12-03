"""Tests for running fail_over_cr_vip on a host without the VPC metadata service.

Covers the iam_token, vpc_id and zone_map parameters. No IBM Cloud, no
Pacemaker and no root are needed: the VPC API, the instance metadata service
and 'ip a' are all faked.

Usage:
  python3 -m unittest discover -s tests -p "test_*.py" -v

This file must stay valid on Python 3.9: no 'X | Y' type unions, no 'match'.
"""
import inspect
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from ibm_cloud_fail_over import ibm_cloud_fail_over as lib  # noqa: E402

EXT_IP_1 = "10.240.0.4"
EXT_IP_2 = "10.240.64.4"
ZONE_1 = "us-south-1"
ZONE_2 = "us-south-2"
ZONE_MAP = "{}:{};{}:{}".format(EXT_IP_1, ZONE_1, EXT_IP_2, ZONE_2)
VPC_URL = "https://us-south.iaas.cloud.ibm.com"
VIP = "192.168.100.1"
METADATA = {"vpc": {"id": "vpc-meta"}, "zone": {"name": "zone-meta"}}


def ip_a_with(*addresses):
    """Return text shaped like 'ip a' output for a host owning `addresses`."""
    out = "1: lo: <LOOPBACK,UP,LOWER_UP> mtu 65536\n    inet 127.0.0.1/8 scope host lo\n"
    for a in addresses:
        out += "    inet {}/24 scope global eth0\n".format(a)
    return out


class FakeCloud:
    """Fake VPC API: one internet-ingress routing table with one route in zone 1."""

    def __init__(self, route_next_hop=EXT_IP_1, route_zone=ZONE_1):
        self.calls = []
        self.vpc_ids = []
        self.route_next_hop = route_next_hop
        self.route_zone = route_zone

    def request(self, method, path, headers=None, body=None):
        self.calls.append((method, path, body))
        self.vpc_ids.append(path.split("/")[3] if path.startswith("/v1/vpcs/") else None)
        if method == "GET" and "/routes?" in path:
            return {"routes": [{
                "id": "r1", "name": "vip-route",
                "destination": VIP + "/32",
                "zone": {"name": self.route_zone},
                "advertise": True, "priority": 2,
                "next_hop": {"address": self.route_next_hop},
            }]}
        if method == "GET" and "/routing_tables?" in path:
            return {"routing_tables": [{"id": "rt1", "name": "tbl",
                                        "route_internet_ingress": True}]}
        return {}

    def of(self, method):
        return [c for c in self.calls if c[0] == method]


class Base(unittest.TestCase):

    def setUp(self):
        self.ip_a_output = ip_a_with()
        self.cloud = FakeCloud()

        def fake_run(cmd, *a, **k):
            return subprocess.CompletedProcess(cmd, 0, self.ip_a_output, "")

        self.metadata = mock.Mock(return_value=METADATA)
        for p in (
            mock.patch.object(lib, "run", side_effect=fake_run),
            mock.patch.object(lib.HAFailOver, "_make_api_request",
                              side_effect=lambda *a, **k: self.cloud.request(*a, **k)),
            mock.patch.object(lib.HAFailOver, "get_instance_metadata", self.metadata),
            mock.patch.object(lib, "v", return_value="0.0.0-test"),
        ):
            p.start()
            self.addCleanup(p.stop)

    def as_node(self, ip):
        self.ip_a_output = ip_a_with(ip)

    def token_file(self, content):
        handle = tempfile.NamedTemporaryFile("w", delete=False, suffix=".token")
        self.addCleanup(os.unlink, handle.name)
        handle.write(content)
        handle.close()
        return handle.name

    def cr_vip(self, cmd, **kwargs):
        return lib.fail_over_cr_vip(cmd, VPC_URL, EXT_IP_1, EXT_IP_2, **kwargs)


class TestTokenPrecedence(Base):
    """get_token(): iam_token, then api_key, then the trusted profile."""

    def make(self, apikey=None, iam_token=""):
        h = lib.HAFailOver()
        h.apikey = apikey
        h.iam_token = iam_token
        return h

    def run_get_token(self, h):
        with mock.patch.object(lib.HAFailOver, "_get_token_from_apikey",
                               return_value="Bearer from-apikey") as apikey_path, \
             mock.patch.object(lib.HAFailOver, "_get_token_from_tp",
                               return_value="Bearer from-tp") as tp_path:
            return h.get_token(), apikey_path, tp_path

    def test_iam_token_beats_api_key(self):
        token, apikey_path, tp_path = self.run_get_token(self.make("key", "tok"))
        self.assertEqual(token, "Bearer tok")
        apikey_path.assert_not_called()
        tp_path.assert_not_called()

    def test_api_key_beats_trusted_profile(self):
        token, _, tp_path = self.run_get_token(self.make("key"))
        self.assertEqual(token, "Bearer from-apikey")
        tp_path.assert_not_called()

    def test_empty_api_key_falls_back_to_trusted_profile(self):
        # fail_over_cr_vip sets apikey to "" when none is given; that must not
        # send an empty key to IAM.
        token, apikey_path, _ = self.run_get_token(self.make(""))
        self.assertEqual(token, "Bearer from-tp")
        apikey_path.assert_not_called()

    def test_no_credentials_uses_trusted_profile(self):
        token, _, _ = self.run_get_token(self.make(None))
        self.assertEqual(token, "Bearer from-tp")


class TestIamToken(Base):
    """_get_token_from_iam_token(): value, @file, whitespace, Bearer prefix."""

    def token(self, value):
        h = lib.HAFailOver()
        h.iam_token = value
        return h.get_token()

    def test_plain_token_gets_bearer_prefix(self):
        self.assertEqual(self.token("abc.def.ghi"), "Bearer abc.def.ghi")

    def test_existing_bearer_prefix_is_kept_once(self):
        self.assertEqual(self.token("Bearer abc"), "Bearer abc")
        self.assertEqual(self.token("bearer abc"), "Bearer abc")

    def test_whitespace_is_stripped(self):
        self.assertEqual(self.token("  abc\n"), "Bearer abc")

    def test_file_token_is_read(self):
        self.assertEqual(self.token("@" + self.token_file("abc\n")), "Bearer abc")

    def test_file_is_re_read_on_every_call(self):
        path = self.token_file("first")
        h = lib.HAFailOver()
        h.iam_token = "@" + path
        self.assertEqual(h.get_token(), "Bearer first")
        with open(path, "w", encoding="utf-8") as f:
            f.write("second")
        self.assertEqual(h.get_token(), "Bearer second")

    def test_missing_file_raises(self):
        with self.assertRaises(lib.ApiException):
            self.token("@/nonexistent/iam.token")

    def test_empty_file_raises(self):
        with self.assertRaises(lib.ApiException):
            self.token("@" + self.token_file("  \n"))

    def test_token_is_not_in_the_error_message(self):
        with self.assertRaises(lib.ApiException) as ctx:
            self.token("@/nonexistent/iam.token")
        self.assertNotIn("Bearer", str(ctx.exception))


class TestZoneMapParsing(Base):
    """HAFailOver.get_zone_from_map()."""

    def make(self, local_ip=EXT_IP_1):
        h = lib.HAFailOver()
        h.ext_ip_1 = EXT_IP_1
        h.ext_ip_2 = EXT_IP_2
        h.local_ip = local_ip
        return h

    def test_picks_the_entry_of_the_local_ip(self):
        self.assertEqual(self.make(EXT_IP_1).get_zone_from_map(ZONE_MAP), ZONE_1)
        self.assertEqual(self.make(EXT_IP_2).get_zone_from_map(ZONE_MAP), ZONE_2)

    def test_whitespace_and_trailing_separator_are_tolerated(self):
        zone_map = " {} : {} ; {}:{} ;".format(EXT_IP_1, ZONE_1, EXT_IP_2, ZONE_2)
        self.assertEqual(self.make(EXT_IP_2).get_zone_from_map(zone_map), ZONE_2)

    def test_single_zone_map_repeats_the_zone(self):
        zone_map = "{}:{};{}:{}".format(EXT_IP_1, ZONE_1, EXT_IP_2, ZONE_1)
        self.assertEqual(self.make(EXT_IP_2).get_zone_from_map(zone_map), ZONE_1)

    def test_ipv6_key_is_split_on_the_last_colon(self):
        h = lib.HAFailOver()
        h.ext_ip_1 = "fd00::4"
        h.ext_ip_2 = "fd00::5"
        h.local_ip = "fd00::5"
        self.assertEqual(h.get_zone_from_map("fd00::4:z1;fd00:0::5:z2"), "z2")

    def test_malformed_maps_raise(self):
        bad = {
            "empty": "",
            "only separators": " ; ; ",
            "no colon": EXT_IP_1,
            "empty zone": EXT_IP_1 + ":",
            "empty key": ":" + ZONE_1,
            "not an ip": "node1:" + ZONE_1,
            "duplicate": "{}:{};{}:{}".format(EXT_IP_1, ZONE_1, EXT_IP_1, ZONE_2),
            "duplicate in another form": "10.240.0.4:{};010.240.0.4:{}".format(ZONE_1, ZONE_2),
            "key is neither node": "10.0.0.9:" + ZONE_1,
        }
        for name, zone_map in bad.items():
            with self.subTest(name):
                with self.assertRaises(lib.ApiException):
                    self.make().get_zone_from_map(zone_map)

    def test_no_entry_for_this_node_raises_when_required(self):
        h = self.make(EXT_IP_2)
        with self.assertRaises(lib.ApiException):
            h.get_zone_from_map("{}:{}".format(EXT_IP_1, ZONE_1))

    def test_unknown_local_ip_raises_when_required(self):
        with self.assertRaises(lib.ApiException):
            self.make("").get_zone_from_map(ZONE_MAP)

    def test_missing_entry_is_allowed_when_not_required(self):
        self.assertEqual(self.make("").get_zone_from_map(ZONE_MAP, required=False), "")

    def test_malformed_map_raises_even_when_not_required(self):
        with self.assertRaises(lib.ApiException):
            self.make("").get_zone_from_map("garbage", required=False)


class TestFailOverCrVip(Base):
    """fail_over_cr_vip() with and without the new parameters."""

    def test_defaults_behave_as_before(self):
        self.as_node(EXT_IP_1)
        self.cloud.route_next_hop = EXT_IP_2
        self.cloud.route_zone = "zone-meta"
        self.cr_vip("SET")
        self.metadata.assert_called_once()
        self.assertEqual({v for v in self.cloud.vpc_ids if v}, {"vpc-meta"})
        self.assertEqual(len(self.cloud.of("PATCH")), 1)

    def test_no_metadata_when_vpc_id_and_zone_map_are_given(self):
        self.as_node(EXT_IP_1)
        self.cloud.route_next_hop = EXT_IP_2
        self.cr_vip("SET", vpc_id="vpc-given", zone_map=ZONE_MAP)
        self.metadata.assert_not_called()
        self.assertEqual({v for v in self.cloud.vpc_ids if v}, {"vpc-given"})

    def test_metadata_fills_in_what_is_not_given(self):
        self.as_node(EXT_IP_1)
        self.cloud.route_next_hop = EXT_IP_2
        self.cr_vip("SET", vpc_id="vpc-given")
        self.metadata.assert_called_once()
        self.cr_vip("SET", zone_map=ZONE_MAP)
        self.assertEqual(self.metadata.call_count, 2)

    def test_each_node_uses_its_own_zone_from_the_same_map(self):
        # The route is in zone 1. Node 1 owns zone 1, so it patches the route in
        # place. Node 2 owns zone 2, so it deletes it and creates it in zone 2.
        self.as_node(EXT_IP_1)
        self.cloud.route_next_hop = EXT_IP_2
        self.cr_vip("SET", vpc_id="v", zone_map=ZONE_MAP)
        self.assertEqual(len(self.cloud.of("PATCH")), 1)
        self.assertEqual(self.cloud.of("POST"), [])

        self.cloud = FakeCloud(route_next_hop=EXT_IP_1, route_zone=ZONE_1)
        self.as_node(EXT_IP_2)
        self.cr_vip("SET", vpc_id="v", zone_map=ZONE_MAP)
        self.assertEqual(len(self.cloud.of("DELETE")), 1)
        created = json.loads(self.cloud.of("POST")[0][2])
        self.assertEqual(created["zone"], {"name": ZONE_2})
        self.assertEqual(created["next_hop"], {"address": EXT_IP_2})

    def test_set_with_unknown_local_ip_raises(self):
        with self.assertRaises(lib.ApiException):
            self.cr_vip("SET", vpc_id="v", zone_map=ZONE_MAP)
        self.assertEqual(self.cloud.calls, [])

    def test_get_does_not_need_a_local_zone(self):
        # monitor (GET) must work on a host that owns neither address.
        self.cloud.route_next_hop = EXT_IP_1
        self.assertEqual(self.cr_vip("GET", vpc_id="v", zone_map=ZONE_MAP), EXT_IP_1)

    def test_get_still_rejects_a_malformed_zone_map(self):
        with self.assertRaises(lib.ApiException):
            self.cr_vip("GET", vpc_id="v", zone_map="garbage")

    def test_iam_token_is_set_on_the_handler(self):
        self.as_node(EXT_IP_1)
        created = []
        original = lib.HAFailOver

        def spy(*args, **kwargs):
            instance = original(*args, **kwargs)
            created.append(instance)
            return instance

        with mock.patch.object(lib, "HAFailOver", side_effect=spy):
            self.cr_vip("GET", iam_token="tok", vpc_id="v", zone_map=ZONE_MAP)
        self.assertEqual(created[0].iam_token, "tok")


class TestBackwardCompatibility(Base):
    """The new parameters are optional: existing callers must keep working.

    The resource agent ibm-cloud-vpc-cr-vip calls fail_over_cr_vip with seven
    positional arguments and nothing else. These tests call it exactly like that.
    """

    OLD_ARGS = ("https://us-south.iaas.cloud.ibm.com", EXT_IP_1, EXT_IP_2,
                "key", "eth0", VIP)

    def old_call(self, cmd, *args):
        """Call the way the agent does: positional only, no new parameters."""
        return lib.fail_over_cr_vip(cmd, *(args or self.OLD_ARGS))

    def test_new_parameters_are_optional_with_empty_defaults(self):
        params = inspect.signature(lib.fail_over_cr_vip).parameters
        for name in ("iam_token", "vpc_id", "zone_map"):
            with self.subTest(name):
                self.assertIn(name, params)
                self.assertEqual(params[name].default, "")

    def test_only_the_original_parameters_are_required(self):
        required = [name for name, p in inspect.signature(lib.fail_over_cr_vip).parameters.items()
                    if p.default is inspect.Parameter.empty]
        self.assertEqual(required, ["cmd", "vpc_url", "ext_ip_1", "ext_ip_2"])

    def test_original_positional_order_is_unchanged(self):
        # New parameters were appended, so existing positional calls keep their meaning.
        names = list(inspect.signature(lib.fail_over_cr_vip).parameters)
        self.assertEqual(names[:7], ["cmd", "vpc_url", "ext_ip_1", "ext_ip_2",
                                     "api_key", "interface_name", "vip_addresses"])
        self.assertEqual(names[7:], ["iam_token", "vpc_id", "zone_map"])

    def test_minimal_call_without_optional_parameters(self):
        # Even api_key, interface_name and vip_addresses may be left out.
        self.as_node(EXT_IP_1)
        self.cloud.route_next_hop = EXT_IP_2
        self.cloud.route_zone = METADATA["zone"]["name"]
        lib.fail_over_cr_vip("SET", VPC_URL, EXT_IP_1, EXT_IP_2)
        self.assertEqual(len(self.cloud.of("PATCH")), 1)

    def test_get_set_and_unset_work_without_the_new_parameters(self):
        self.as_node(EXT_IP_1)
        self.cloud.route_next_hop = EXT_IP_2
        self.cloud.route_zone = METADATA["zone"]["name"]
        self.assertEqual(self.old_call("GET"), EXT_IP_2)
        self.assertEqual(self.old_call("SET"), EXT_IP_1)
        self.assertEqual(len(self.cloud.of("PATCH")), 1)
        self.assertEqual(self.old_call("UNSET"), "")

    def test_vpc_and_zone_still_come_from_metadata(self):
        self.as_node(EXT_IP_1)
        self.cloud.route_next_hop = EXT_IP_2
        self.cloud.route_zone = "zone-meta"
        self.old_call("SET")
        self.metadata.assert_called_once()
        self.assertEqual({v for v in self.cloud.vpc_ids if v}, {"vpc-meta"})
        # The route is already in the metadata zone, so it is patched, not recreated.
        self.assertEqual(len(self.cloud.of("PATCH")), 1)
        self.assertEqual(self.cloud.of("DELETE"), [])

    def test_route_in_another_zone_is_recreated_in_the_metadata_zone(self):
        self.as_node(EXT_IP_1)
        self.cloud.route_next_hop = EXT_IP_2
        self.cloud.route_zone = "other-zone"
        self.old_call("SET")
        created = json.loads(self.cloud.of("POST")[0][2])
        self.assertEqual(created["zone"], {"name": "zone-meta"})

    def test_host_owning_neither_address_still_toggles(self):
        # No zone_map, so no "local node" is required: the old toggle still works.
        self.cloud.route_next_hop = EXT_IP_1
        self.cloud.route_zone = METADATA["zone"]["name"]
        self.old_call("SET")
        patched = json.loads(self.cloud.of("PATCH")[0][2])
        self.assertEqual(patched["next_hop"], {"address": EXT_IP_2})

    def test_token_still_comes_from_api_key_then_trusted_profile(self):
        # Without iam_token the earlier order is unchanged.
        h = lib.HAFailOver()
        h.apikey = "key"
        with mock.patch.object(lib.HAFailOver, "_get_token_from_apikey",
                               return_value="Bearer k") as apikey_path:
            self.assertEqual(h.get_token(), "Bearer k")
        apikey_path.assert_called_once()

        h = lib.HAFailOver()
        h.apikey = None
        with mock.patch.object(lib.HAFailOver, "_get_token_from_tp",
                               return_value="Bearer tp") as tp_path:
            self.assertEqual(h.get_token(), "Bearer tp")
        tp_path.assert_called_once()

    def test_handler_defaults_leave_iam_token_unset(self):
        self.assertEqual(lib.HAFailOver().iam_token, "")


if __name__ == "__main__":
    unittest.main()
