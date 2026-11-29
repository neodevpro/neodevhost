import argparse
import asyncio
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

import dns.message
import dns.name
import dns.rcode

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "check-dead-domains.py"
SPEC = importlib.util.spec_from_file_location("check_dead_domains", SCRIPT)
checker = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = checker
SPEC.loader.exec_module(checker)


def make_args(**overrides):
    args = argparse.Namespace(tries=2, sinkhole_dead=False, no_confirm=False)
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


class FakeTransport(checker.ResolverPool):
    def __init__(self, answers, endpoints=None):
        super().__init__(
            endpoints
            or [
                checker.Endpoint("overseas", "fake-overseas"),
                checker.Endpoint("china", "fake-china"),
            ]
        )
        self.answers = answers
        self.calls = []

    async def query(self, name, rdtype, tries, endpoint_index=None):
        self.calls.append((name, rdtype, endpoint_index))
        answer = self.answers[(name, rdtype)]
        return answer(endpoint_index) if callable(answer) else answer

    def next_confirmation_pair(self):
        return (0, 1)


class ProbeTests(unittest.TestCase):
    def probe(self, answers, name="example.com", sinkhole_dead=False):
        transport = FakeTransport(answers)
        status = asyncio.run(checker._probe(transport, name, 2, sinkhole_dead))
        return status, transport

    def test_nodata_is_alive(self):
        status, transport = self.probe({("example.com", "A"): checker.Lookup("nodata")})
        self.assertEqual(status, checker.ALIVE)
        self.assertEqual(transport.calls, [("example.com", "A", None)])

    def test_nxdomain_with_cname_is_alive(self):
        status, _ = self.probe(
            {("example.com", "A"): checker.Lookup("nxdomain", (), True)}
        )
        self.assertEqual(status, checker.ALIVE)

    def test_nxdomain_without_cname_is_dead(self):
        status, _ = self.probe({("example.com", "A"): checker.Lookup("nxdomain")})
        self.assertEqual(status, checker.DEAD)

    def test_address_record_is_alive(self):
        status, _ = self.probe(
            {("example.com", "A"): checker.Lookup("yes", ("192.0.2.1",))}
        )
        self.assertEqual(status, checker.ALIVE)

    def test_sinkhole_with_real_aaaa_is_alive(self):
        status, _ = self.probe(
            {
                ("example.com", "A"): checker.Lookup("yes", ("0.0.0.0",)),
                ("example.com", "AAAA"): checker.Lookup("yes", ("2001:db8::1",)),
            }
        )
        self.assertEqual(status, checker.ALIVE)

    def test_sinkhole_only_is_sinkholed(self):
        answers = {
            ("example.com", "A"): checker.Lookup("yes", ("0.0.0.0",)),
            ("example.com", "AAAA"): checker.Lookup("nodata"),
        }
        status, _ = self.probe(answers)
        self.assertEqual(status, checker.SINKHOLED)
        status, _ = self.probe(answers, sinkhole_dead=True)
        self.assertEqual(status, checker.DEAD)

    def test_error_is_unknown(self):
        status, _ = self.probe({("example.com", "A"): checker.Lookup("error")})
        self.assertEqual(status, checker.UNKNOWN)


class ConfirmTests(unittest.TestCase):
    def confirm(self, answers, name="example.com"):
        transport = FakeTransport(answers)
        status = asyncio.run(checker._confirm_dead(transport, name, make_args()))
        return status, transport

    def test_both_resolvers_nxdomain_is_dead(self):
        status, transport = self.confirm(
            {
                ("example.com", "SOA"): lambda index: checker.Lookup(
                    "nxdomain", (), False, f"fake-{index}"
                )
            }
        )
        self.assertEqual(status, checker.DEAD)
        self.assertEqual([call[2] for call in transport.calls], [0, 1])

    def test_one_resolver_noerror_is_alive(self):
        status, _ = self.confirm(
            {
                ("example.com", "SOA"): lambda index: checker.Lookup(
                    "nxdomain" if index == 0 else "nodata"
                )
            }
        )
        self.assertEqual(status, checker.ALIVE)

    def test_cname_owner_is_alive(self):
        status, _ = self.confirm(
            {
                ("example.com", "SOA"): lambda index: checker.Lookup(
                    "nxdomain", (), index == 0
                )
            }
        )
        self.assertEqual(status, checker.ALIVE)

    def test_error_is_unknown(self):
        status, _ = self.confirm(
            {
                ("example.com", "SOA"): lambda index: checker.Lookup(
                    "nxdomain" if index == 0 else "error"
                )
            }
        )
        self.assertEqual(status, checker.UNKNOWN)


class NxdomainTests(unittest.TestCase):
    def test_finds_response_for_queried_name(self):
        qname = dns.name.from_text("example.com")
        response = dns.message.make_response(dns.message.make_query(qname, "A"))
        response.set_rcode(dns.rcode.NXDOMAIN)
        exc = checker.dns.resolver.NXDOMAIN(qnames=[qname], responses={qname: response})
        self.assertIs(checker._nxdomain_response(exc, "example.com"), response)


class ResolverPoolTests(unittest.TestCase):
    def test_cross_region_pair(self):
        pool = checker.ResolverPool(
            [checker.Endpoint("overseas", "a"), checker.Endpoint("china", "b")]
        )
        self.assertTrue(pool.has_cross_region_pair())
        self.assertTrue(pool.can_confirm(strict=True))
        self.assertEqual(pool.next_confirmation_pair(), (0, 1))

    def test_same_region_rejected_in_strict_mode(self):
        pool = checker.ResolverPool(
            [checker.Endpoint("china", "a"), checker.Endpoint("china", "b")]
        )
        self.assertFalse(pool.can_confirm(strict=True))
        self.assertTrue(pool.can_confirm(strict=False))

    def test_single_endpoint_cannot_confirm(self):
        pool = checker.ResolverPool([checker.Endpoint("china", "a")])
        self.assertFalse(pool.can_confirm(strict=False))
        self.assertIsNone(pool.next_confirmation_pair())

    def test_custom_endpoints_may_confirm_without_regions(self):
        pool = checker.ResolverPool(
            [checker.Endpoint("custom", "a"), checker.Endpoint("custom", "b")]
        )
        self.assertTrue(pool.can_confirm(strict=True))


class FakeContext:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return None


class RunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.input = Path(self.temp.name) / "input"
        self.output = Path(self.temp.name) / "deadblock"
        self.args = argparse.Namespace(
            input=str(self.input),
            output=str(self.output),
            fresh=False,
            limit=0,
            dry_run=False,
            concurrency=4,
            no_retry=True,
            tries=1,
            sinkhole_dead=False,
            no_confirm=False,
        )
        original_build = checker.build_transport
        original_check = checker.check_names
        self.addCleanup(setattr, checker, "build_transport", original_build)
        self.addCleanup(setattr, checker, "check_names", original_check)

        async def fake_build(_args):
            return FakeContext()

        checker.build_transport = fake_build

    def run_with(self, fake_check):
        checker.check_names = fake_check
        return asyncio.run(checker.run(self.args))

    def test_failed_unknown_gate_does_not_replace_output(self):
        self.input.write_text("a.example\nb.example\n", encoding="utf-8")
        self.output.write_text("old-dead.example\n", encoding="utf-8")

        async def fake_check(_transport, names, _semaphore, _args, _batch, _dead, _on_batch):
            counts = {checker.DEAD: 0, checker.ALIVE: 0, checker.UNKNOWN: len(names), checker.SINKHOLED: 0}
            return counts, list(names)

        self.assertEqual(self.run_with(fake_check), 1)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "old-dead.example\n")
        self.assertFalse(self.output.with_name("deadblock.tmp").exists())

    def test_unknown_previous_dead_is_retained(self):
        self.input.write_text("a.example\nb.example\n", encoding="utf-8")
        self.output.write_text("old-dead.example\n", encoding="utf-8")

        async def fake_check(_transport, names, _semaphore, _args, _batch, dead, _on_batch):
            self.assertIn("old-dead.example", names)
            counts = {checker.DEAD: 0, checker.ALIVE: len(names) - 1, checker.UNKNOWN: 1, checker.SINKHOLED: 0}
            return counts, ["old-dead.example"]

        self.assertEqual(self.run_with(fake_check), 0)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "old-dead.example\n")

    def test_confirmed_dead_replaces_output(self):
        self.input.write_text("a.example\nb.example\n", encoding="utf-8")
        self.output.write_text("old-dead.example\n", encoding="utf-8")

        async def fake_check(_transport, names, _semaphore, _args, _batch, dead, _on_batch):
            dead.add("a.example")
            counts = {checker.DEAD: 1, checker.ALIVE: len(names) - 1, checker.UNKNOWN: 0, checker.SINKHOLED: 0}
            return counts, []

        self.assertEqual(self.run_with(fake_check), 0)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "a.example\n")


if __name__ == "__main__":
    unittest.main()
