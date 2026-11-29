#!/usr/bin/env python3
"""Bulk dead-domain checker.

Reads a domain list (default: ``block``) plus every name already recorded in
the output file (default: ``deadblock``), resolves all of them concurrently and
writes the names that no longer exist to the output file. Each run re-checks the
whole accumulated list, so domains that came back to life disappear while dead
names that upstream dropped from its list are kept.

Only a name that returns NXDOMAIN *without* a CNAME is considered dead. A
NOERROR answer, including NODATA, proves the name exists: empty non-terminals,
mail-only names, TXT-only names and CNAME owners are all alive. An NXDOMAIN
caused by a dead CNAME target still proves the owner exists.

A dead candidate is confirmed by two independently selected resolvers (one
overseas and one China when possible) using SOA queries. Names that cannot be
resolved because of timeouts or broken authoritative servers are reported as
unknown and never added to the list. A single endpoint is only accepted with
``--no-confirm``, which is meant for debugging because it breaks independence.

Resolution uses DNS over HTTPS when possible (immune to local DNS filtering and
to firewalls that block UDP/53), falls back to the same JSON API over plain HTTP
when TLS is blocked, and finally to plain UDP resolvers. Pools that cannot offer
two independent endpoints are skipped unless ``--no-confirm`` is set. Results
are written to ``<output>.tmp`` after every batch and only replace the output
file when the run completes and the unknown-rate gate passes, so a failed run
never truncates the previous list.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import aiohttp
import dns.asyncresolver
import dns.exception
import dns.resolver

DEAD = "dead"
ALIVE = "alive"
UNKNOWN = "unknown"
SINKHOLED = "sinkholed"

# Every resolver is tagged with the region it is operated from. A run must not
# depend on a single network, so the pools below are probed at startup and a
# pool is only accepted when it still has enough of both.
#
# DoH here means the JSON API (status/answer fields); endpoints that only speak
# RFC 8484 wire format (Quad9, Mullvad, OpenDNS, dns0.eu, ...) cannot be used.
# `https://dns.adguard-dns.com/resolve` does answer JSON, but it fronts a
# filtering service that returns NXDOMAIN for ad domains by design, so it must
# never be part of a liveness check. `https://dns-unfiltered.adguard-dns.com`
# answers without a `Status` field. NextDNS works but bills by query.
HTTPS_ENDPOINTS = (
    ("overseas", "https://cloudflare-dns.com/dns-query"),
    ("overseas", "https://dns.google/resolve"),
    ("overseas", "https://doh.sb/dns-query"),
    ("china", "https://dns.alidns.com/resolve"),
    ("china", "https://doh.pub/dns-query"),
    ("china", "https://doh.360.cn/resolve"),
)
# Plain HTTP is only a fallback for networks that block TLS; it is unencrypted.
# Aliyun is the only provider that still speaks the JSON API over plaintext
# (everyone else - Cloudflare, Google, Quad9, DoH.sb - redirects to HTTPS), so
# this pool is China-only and has a single endpoint. A single endpoint cannot
# independently confirm a dead domain, so auto mode skips it and strict mode
# fails; --no-confirm is the explicit debugging escape hatch.
HTTP_ENDPOINTS = (
    ("china", "http://223.5.5.5/resolve"),
)
UDP_RESOLVERS = (
    ("overseas", "1.1.1.1"),
    ("overseas", "8.8.8.8"),
    ("overseas", "9.9.9.10"),  # Quad9 unfiltered: the filtered edition answers NXDOMAIN for malware
    ("overseas", "208.67.222.222"),
    ("china", "223.5.5.5"),
    ("china", "119.29.29.29"),
    ("china", "114.114.114.114"),
)
SINKHOLE_ADDRESSES = frozenset({"0.0.0.0", "127.0.0.1", "::", "::1"})
RRTYPE_NUMBERS = {"A": 1, "AAAA": 28, "SOA": 6}


@dataclass(frozen=True)
class Endpoint:
    region: str
    value: str


@dataclass(frozen=True)
class Lookup:
    """One DNS answer, tagged with the resolver that produced it."""

    kind: str  # yes | nodata | nxdomain | error
    addresses: tuple[str, ...] = ()
    has_cname: bool = False
    resolver: str = ""
    region: str = ""


def _region_counts(pairs: list[tuple[str, str]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for region, _ in pairs:
        counts[region] = counts.get(region, 0) + 1
    return counts


def _interleave(pairs: list[tuple[str, str]]) -> list[Endpoint]:
    """Alternate regions so two consecutive queries never share a network."""
    buckets: dict[str, list[str]] = {}
    for region, value in pairs:
        buckets.setdefault(region, []).append(value)
    # Known regions first, anything else (custom endpoints) after them.
    order = ["overseas", "china"] + [region for region in buckets if region not in ("overseas", "china")]
    ordered: list[Endpoint] = []
    for index in range(max((len(values) for values in buckets.values()), default=0)):
        for region in order:
            if index < len(buckets.get(region, ())):
                ordered.append(Endpoint(region, buckets[region][index]))
    return ordered


async def _probe_pool(pool: tuple[tuple[str, str], ...], probe, timeout: float) -> list[tuple[str, str]]:
    results = await asyncio.gather(*(probe(value, timeout) for _, value in pool))
    return [pair for pair, ok in zip(pool, results) if ok]


async def _select(
    label: str,
    pool: tuple[tuple[str, str], ...],
    probe,
    args: argparse.Namespace,
    min_overseas: int | None = None,
    min_china: int | None = None,
) -> list[Endpoint] | None:
    """Return the reachable endpoints of a pool, or None when it is unusable.

    A pool is accepted when it still has ``--min-overseas`` overseas and
    ``--min-china`` China endpoints (3 + 3 when everything is healthy). Pools
    that fall short are still used with a warning unless ``--strict-resolvers``
    is set, so a restricted network degrades instead of failing outright.
    """
    reachable = await _probe_pool(pool, probe, args.timeout)
    if not reachable:
        print(f"{label}: no endpoint reachable", file=sys.stderr)
        return None

    required_overseas = args.min_overseas if min_overseas is None else min_overseas
    required_china = args.min_china if min_china is None else min_china
    counts = _region_counts(reachable)
    overseas = counts.get("overseas", 0)
    china = counts.get("china", 0)
    detail = f"{overseas} overseas, {china} china"

    if overseas >= required_overseas and china >= required_china:
        endpoints = _interleave(reachable)
        print(f"using {label} ({detail}): {', '.join(endpoint.value for endpoint in endpoints)}")
        return endpoints

    if args.strict_resolvers:
        print(f"{label} is below the required mix ({detail}); --strict-resolvers is set", file=sys.stderr)
        return None

    print(f"warning: {label} is degraded ({detail}); continuing with what is reachable", file=sys.stderr)
    return _interleave(reachable)



class ResolverPool:
    """Shared endpoint selection and confirmation-pair logic."""

    def __init__(self, endpoints: list[Endpoint]) -> None:
        if not endpoints:
            raise ValueError("a resolver pool needs at least one endpoint")
        self.endpoints = endpoints
        self._cycle = itertools.cycle(range(len(endpoints)))
        self._cross_pairs = [
            (i, j)
            for i, first in enumerate(endpoints)
            for j, second in enumerate(endpoints)
            if i < j and first.region != second.region and first.value != second.value
        ]
        self._same_region_pairs = [
            (i, j)
            for i, first in enumerate(endpoints)
            for j, second in enumerate(endpoints)
            if i < j and first.region == second.region and first.value != second.value
        ]
        self._confirm_cycle = (
            itertools.cycle(self._cross_pairs or self._same_region_pairs)
            if (self._cross_pairs or self._same_region_pairs)
            else None
        )

    def has_cross_region_pair(self) -> bool:
        return bool(self._cross_pairs)

    def can_confirm(self, strict: bool) -> bool:
        if strict and not self._cross_pairs:
            # Explicit custom endpoints carry no region metadata; two distinct
            # endpoints are the best independence guarantee available.
            return all(endpoint.region == "custom" for endpoint in self.endpoints) and bool(
                self._same_region_pairs
            )
        return bool(self._cross_pairs or self._same_region_pairs)

    def next_confirmation_pair(self) -> tuple[int, int] | None:
        return next(self._confirm_cycle) if self._confirm_cycle is not None else None


class DohTransport(ResolverPool):
    """DNS over HTTPS using the JSON API of Cloudflare and Google."""

    def __init__(self, endpoints: list[Endpoint], timeout: float, concurrency: int) -> None:
        super().__init__(endpoints)
        self._timeout = timeout
        self._session: aiohttp.ClientSession | None = None
        self._connector_limit = concurrency + 10

    async def __aenter__(self) -> "DohTransport":
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=self._timeout),
            connector=aiohttp.TCPConnector(limit=self._connector_limit, ttl_dns_cache=600),
        )
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._session is not None:
            await self._session.close()

    async def query(self, name: str, rdtype: str, tries: int, endpoint_index: int | None = None) -> Lookup:
        endpoint = self.endpoints[0]
        for attempt in range(tries):
            index = endpoint_index if endpoint_index is not None else next(self._cycle)
            endpoint = self.endpoints[index]
            try:
                assert self._session is not None
                async with self._session.get(
                    endpoint.value,
                    params={"name": name, "type": rdtype},
                    headers={"accept": "application/dns-json"},
                ) as response:
                    response.raise_for_status()
                    payload = await response.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                if attempt + 1 < tries:
                    await asyncio.sleep(0.2 * (attempt + 1))
                    continue
                return Lookup("error", resolver=endpoint.value, region=endpoint.region)

            if not isinstance(payload, dict):
                return Lookup("error", resolver=endpoint.value, region=endpoint.region)

            status = payload.get("Status", 2)
            raw_answers = payload.get("Answer", [])
            answers = (
                [record for record in raw_answers if isinstance(record, dict)]
                if isinstance(raw_answers, list)
                else []
            )
            has_cname = any(record.get("type") == 5 for record in answers)
            if status == 3:
                return Lookup("nxdomain", (), has_cname, endpoint.value, endpoint.region)
            if status != 0:
                if attempt + 1 < tries:
                    await asyncio.sleep(0.2 * (attempt + 1))
                    continue
                return Lookup("error", resolver=endpoint.value, region=endpoint.region)

            wanted = RRTYPE_NUMBERS[rdtype]
            addresses = tuple(
                str(record.get("data", "")) for record in answers if record.get("type") == wanted
            )
            kind = "yes" if addresses else "nodata"
            return Lookup(kind, addresses, has_cname, endpoint.value, endpoint.region)
        return Lookup("error", resolver=endpoint.value, region=endpoint.region)


def split_server(spec: str) -> tuple[str, int]:
    """Split ``host`` or ``host:port`` (IPv6 literals without a port still work)."""
    host, separator, port = spec.rpartition(":")
    if separator and host and port.isdigit() and ":" not in host:
        return host, int(port)
    return spec, 53


def _response_has_cname(response) -> bool:
    if response is None:
        return False
    return any(rrset.rdtype == dns.rdatatype.CNAME for rrset in response.answer)


def _nxdomain_response(exc, name: str):
    """Return the response for the queried name from a dnspython NXDOMAIN."""
    responses = exc.responses() if callable(getattr(exc, "responses", None)) else getattr(exc, "responses", {})
    if not responses:
        return None
    wanted = dns.name.from_text(name)
    if wanted in responses:
        return responses[wanted]
    for qname, response in responses.items():
        if str(qname).rstrip(".").lower() == name.rstrip(".").lower():
            return response
    return next(iter(responses.values()))


class UdpTransport(ResolverPool):
    """Round-robin over plain DNS resolvers so no single server gets hammered."""

    def __init__(self, endpoints: list[Endpoint], timeout: float) -> None:
        super().__init__(endpoints)
        self._resolvers = []
        for endpoint in endpoints:
            if endpoint.value == "system":
                resolver = dns.asyncresolver.Resolver()
            else:
                host, port = split_server(endpoint.value)
                resolver = dns.asyncresolver.Resolver(configure=False)
                resolver.nameservers = [host]
                resolver.port = port
            resolver.timeout = timeout
            resolver.lifetime = timeout
            resolver.retry_servfail = False
            self._resolvers.append(resolver)

    async def __aenter__(self) -> "UdpTransport":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    async def query(self, name: str, rdtype: str, tries: int, endpoint_index: int | None = None) -> Lookup:
        endpoint = self.endpoints[0]
        for attempt in range(tries):
            index = endpoint_index if endpoint_index is not None else next(self._cycle)
            endpoint = self.endpoints[index]
            resolver = self._resolvers[index]
            try:
                answer = await resolver.resolve(
                    name, rdtype, lifetime=resolver.lifetime, raise_on_no_answer=False
                )
            except dns.resolver.NXDOMAIN as exc:
                return Lookup(
                    "nxdomain",
                    (),
                    _response_has_cname(_nxdomain_response(exc, name)),
                    endpoint.value,
                    endpoint.region,
                )
            except dns.exception.DNSException:
                if attempt + 1 < tries:
                    await asyncio.sleep(0.2 * (attempt + 1))
                    continue
                return Lookup("error", resolver=endpoint.value, region=endpoint.region)

            has_cname = _response_has_cname(answer.response)
            if answer.rrset is None:
                return Lookup("nodata", (), has_cname, endpoint.value, endpoint.region)
            if rdtype in ("A", "AAAA"):
                addresses = tuple(rdata.address for rdata in answer)
                return Lookup("yes", addresses, has_cname, endpoint.value, endpoint.region)
            return Lookup("yes", (), has_cname, endpoint.value, endpoint.region)
        return Lookup("error", resolver=endpoint.value, region=endpoint.region)


async def _probe(transport, name: str, tries: int, sinkhole_dead: bool) -> str:
    """Return the liveness of ``name`` using DNS existence, not address types.

    ``NOERROR`` means the name exists even when it has no A/AAAA/MX record:
    empty non-terminals, mail-only names, TXT-only names and CNAME owners all
    belong here. Only ``NXDOMAIN`` without a CNAME proves the queried name is
    absent; an NXDOMAIN caused by a CNAME target still proves the owner exists.
    """
    a = await transport.query(name, "A", tries)
    if a.kind == "error":
        return UNKNOWN
    if a.kind == "nxdomain":
        return ALIVE if a.has_cname else DEAD
    if a.kind == "nodata":
        return ALIVE

    usable = [address for address in a.addresses if address not in SINKHOLE_ADDRESSES]
    if usable or not a.addresses:
        return ALIVE

    # The name exists but only points at 0.0.0.0 / loopback. Check AAAA before
    # calling it sinkholed, then leave the final decision to the caller.
    aaaa = await transport.query(name, "AAAA", tries)
    if aaaa.kind == "error":
        return UNKNOWN
    usable = [address for address in aaaa.addresses if address not in SINKHOLE_ADDRESSES]
    if usable or aaaa.has_cname:
        return ALIVE
    return DEAD if sinkhole_dead else SINKHOLED


async def _confirm_dead(transport, name: str, args: argparse.Namespace) -> str:
    """Confirm a dead candidate with two independent resolvers.

    A is the fast first probe, but SOA is the safest existence type: NOERROR
    (including NODATA) proves the name exists, while NXDOMAIN with a CNAME
    proves the owner exists and only its target is missing.
    """
    pair = transport.next_confirmation_pair()
    if pair is None:
        return UNKNOWN

    first, second = pair
    lookups = await asyncio.gather(
        transport.query(name, "SOA", args.tries, endpoint_index=first),
        transport.query(name, "SOA", args.tries, endpoint_index=second),
    )
    if any(lookup.kind == "error" for lookup in lookups):
        return UNKNOWN
    if all(lookup.kind == "nxdomain" and not lookup.has_cname for lookup in lookups):
        return DEAD
    if any(lookup.has_cname or lookup.kind in ("yes", "nodata") for lookup in lookups):
        return ALIVE
    return UNKNOWN


async def check_and_report(transport, semaphore: asyncio.Semaphore, name: str, args: argparse.Namespace) -> tuple[str, str]:
    async with semaphore:
        status = await _probe(transport, name, args.tries, args.sinkhole_dead)
        if status == DEAD and not args.no_confirm:
            status = await _confirm_dead(transport, name, args)
        return name, status


async def _udp_reachable(server: str, timeout: float) -> bool:
    host, port = split_server(server)
    resolver = dns.asyncresolver.Resolver(configure=False)
    resolver.nameservers = [host]
    resolver.port = port
    resolver.timeout = timeout
    resolver.lifetime = timeout
    resolver.retry_servfail = False
    try:
        await resolver.resolve("example.com", "A", lifetime=timeout)
        return True
    except dns.resolver.NXDOMAIN:
        return True
    except dns.exception.DNSException:
        return False


async def _doh_reachable(endpoint: str, timeout: float) -> bool:
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            async with session.get(
                endpoint, params={"name": "example.com", "type": "A"}, headers={"accept": "application/dns-json"}
            ) as response:
                response.raise_for_status()
                payload = await response.json(content_type=None)
                return isinstance(payload, dict) and payload.get("Status", 2) in (0, 3)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return False


def _confirmation_ready(transport, args: argparse.Namespace, label: str) -> bool:
    if args.no_confirm:
        return True
    if transport.can_confirm(strict=args.strict_resolvers):
        if not transport.has_cross_region_pair():
            print(
                f"warning: dead confirmation for {label} uses multiple endpoints in the same region",
                file=sys.stderr,
            )
        return True
    print(
        f"{label} cannot confirm dead domains with two independent resolvers",
        file=sys.stderr,
    )
    return False


async def build_transport(args: argparse.Namespace):
    mode = "https" if args.transport == "doh" else args.transport
    custom = [endpoint.strip() for endpoint in args.endpoints.split(",") if endpoint.strip()]

    if custom:
        # Explicit endpoints are the caller's decision, so no region rules apply.
        checks = await asyncio.gather(*(_doh_reachable(endpoint, args.timeout) for endpoint in custom))
        endpoints = [
            Endpoint("custom", endpoint) for endpoint, ok in zip(custom, checks) if ok
        ]
        if not endpoints:
            raise SystemExit("no custom DNS endpoint reachable")
        print("using custom DNS endpoints: " + ", ".join(endpoint.value for endpoint in endpoints))
        transport = DohTransport(endpoints, args.timeout, args.concurrency)
        if not _confirmation_ready(transport, args, "custom DNS endpoints"):
            raise SystemExit(
                "custom DNS endpoints cannot confirm dead domains independently; "
                "add a second endpoint or pass --no-confirm for debugging"
            )
        return transport

    if mode in ("auto", "https", "http"):
        https_pool = (("HTTPS", HTTPS_ENDPOINTS),)
        http_pool = (("HTTP", HTTP_ENDPOINTS),)
        pools = https_pool if mode == "https" else http_pool if mode == "http" else https_pool + http_pool

        for label, pool in pools:
            # The plaintext pool is a single China endpoint, so it opts out of
            # the region mix instead of being permanently unusable.
            floor = {"min_overseas": 0, "min_china": 1} if label == "HTTP" else {}
            endpoints = await _select(f"DNS over {label}", pool, _doh_reachable, args, **floor)
            if not endpoints:
                continue
            # The plain HTTP endpoints are heavily rate limited; a few hundred
            # parallel requests already produce SERVFAIL/timeouts.
            if label == "HTTP" and args.concurrency > 200:
                print(f"capping concurrency to 200 for plain HTTP endpoints (requested {args.concurrency})")
                args.concurrency = 200
            transport = DohTransport(endpoints, args.timeout, args.concurrency)
            if not _confirmation_ready(transport, args, f"DNS over {label}"):
                print(f"skipping DNS over {label}: no independent confirmation pair", file=sys.stderr)
                continue
            return transport

        if mode in ("https", "http"):
            raise SystemExit(f"no DNS over {mode.upper()} pool met the resolver requirements")
        print(
            "warning: no DNS over HTTP(S) pool is usable and independently confirmable, falling back to UDP"
        )

    if args.resolvers in ("system", "auto"):
        if args.resolvers == "system":
            transport = UdpTransport([Endpoint("system", "system")], args.timeout)
            if not _confirmation_ready(transport, args, "system resolver"):
                raise SystemExit(
                    "the system resolver cannot confirm dead domains independently; "
                    "pass --no-confirm only for debugging"
                )
            print("using the system resolver")
            return transport

        endpoints = await _select("UDP resolvers", UDP_RESOLVERS, _udp_reachable, args)
        if not endpoints:
            print("warning: no public UDP resolver is reachable, using the system resolver", file=sys.stderr)
            endpoints = [Endpoint("system", "system")]
        transport = UdpTransport(endpoints, args.timeout)
        if not _confirmation_ready(transport, args, "UDP resolvers"):
            raise SystemExit(
                "no independent UDP resolver pair is available; "
                "pass --no-confirm only for debugging"
            )
        return transport

    servers = [server.strip() for server in args.resolvers.split(",") if server.strip()]
    if not servers:
        raise SystemExit("no UDP resolvers were provided")
    transport = UdpTransport([Endpoint("custom", server) for server in servers], args.timeout)
    if not _confirmation_ready(transport, args, "custom UDP resolvers"):
        raise SystemExit(
            "custom UDP resolvers cannot confirm dead domains independently; "
            "add a second resolver or pass --no-confirm for debugging"
        )
    print(f"using UDP resolvers: {', '.join(servers)}")
    return transport


def read_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return path.read_text(encoding="utf-8-sig", errors="replace").splitlines()


def write_domains(path: Path, names: set[str]) -> None:
    path.write_text("".join(f"{name}\n" for name in sorted(names)), encoding="utf-8", newline="\n")


def load_domains(path: Path) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for line in read_lines(path):
        name = line.strip().lower().rstrip(".")
        if not name or name.startswith("#") or name in seen:
            continue
        seen.add(name)
        names.append(name)
    return names


async def check_names(
    transport,
    names: list[str],
    semaphore: asyncio.Semaphore,
    args: argparse.Namespace,
    batch_size: int,
    dead: set[str],
    on_batch,
) -> tuple[dict[str, int], list[str]]:
    counts = {DEAD: 0, ALIVE: 0, UNKNOWN: 0, SINKHOLED: 0}
    unknown: list[str] = []
    tasks: list[asyncio.Task] = []
    checked = 0
    try:
        for start in range(0, len(names), batch_size):
            batch = names[start : start + batch_size]
            tasks = [asyncio.create_task(check_and_report(transport, semaphore, name, args)) for name in batch]
            for task in asyncio.as_completed(tasks):
                name, status = await task
                checked += 1
                counts[status] += 1
                if status == DEAD:
                    dead.add(name)
                elif status == UNKNOWN:
                    unknown.append(name)
                if checked % 1000 == 0:
                    print(f"  {checked}/{len(names)} checked, {counts[DEAD]} dead", flush=True)
            on_batch(dead, counts)
    except BaseException:
        for task in tasks:
            task.cancel()
        raise
    return counts, unknown


async def run(args: argparse.Namespace) -> int:
    input_path = Path(args.input)
    output_path = Path(args.output)
    temporary_path = output_path.with_name(f"{output_path.name}.tmp")

    if not input_path.is_file():
        print(f"missing input file: {input_path}", file=sys.stderr)
        return 1

    candidates = load_domains(input_path)
    checked_names = set(candidates)
    previous_dead: set[str] = set()
    if not args.fresh:
        # Domains dropped from the upstream list are still re-checked, otherwise
        # every run would throw away the dead names the list was built for.
        previous_dead = set(load_domains(output_path))
        kept = [name for name in previous_dead if name not in checked_names]
        if kept:
            print(f"re-checking {len(kept)} previously recorded domains")
        candidates.extend(kept)
        checked_names.update(kept)
    if args.limit:
        candidates = candidates[: args.limit]

    print(f"{input_path.name}: {len(candidates)} domains to check")
    if not candidates:
        return 0

    started = time.monotonic()
    dead: set[str] = set()
    totals = {DEAD: 0, ALIVE: 0, UNKNOWN: 0, SINKHOLED: 0}

    def flush(dead_so_far: set[str], _counts: dict[str, int]) -> None:
        if dead_so_far and not args.dry_run:
            write_domains(temporary_path, dead_so_far)

    async with await build_transport(args) as transport:
        semaphore = asyncio.Semaphore(args.concurrency)
        batch_size = max(args.concurrency * 4, 500)
        counts, unknown = await check_names(transport, candidates, semaphore, args, batch_size, dead, flush)
        for key, value in counts.items():
            totals[key] += value

        # A saturated network drops queries; retry those names slowly so they
        # are not silently lost.
        if unknown and not args.no_retry:
            retry_concurrency = max(16, args.concurrency // 8)
            print(f"retrying {len(unknown)} unknown domains with {retry_concurrency} workers", flush=True)
            retry_semaphore = asyncio.Semaphore(retry_concurrency)
            retry_counts, unknown = await check_names(
                transport, unknown, retry_semaphore, args, max(retry_concurrency * 4, 500), dead, flush
            )
            for key, value in retry_counts.items():
                totals[key] += value

    # A transient failure must not erase a previously confirmed verdict. Names
    # that are still unknown keep their previous dead status, but new names are
    # never added on an unknown answer.
    retained = set(unknown) & previous_dead
    if retained:
        dead.update(retained)
        print(f"keeping {len(retained)} previously confirmed dead domains that were unknown this run")

    elapsed = time.monotonic() - started
    print(
        f"{input_path.name}: {len(candidates)} checked in {elapsed:.1f}s - "
        f"{totals[DEAD]} dead, {totals[ALIVE]} alive, {totals[SINKHOLED]} sinkholed, {len(unknown)} unknown"
    )
    if totals[SINKHOLED] and not args.sinkhole_dead:
        print(f"{totals[SINKHOLED]} domains only resolve to 0.0.0.0/loopback; pass --sinkhole-dead to treat them as dead")

    if args.dry_run:
        print("\n".join(sorted(dead)))
        return 0

    # Gate before publishing: a run that could not resolve most names must not
    # replace the previous list, even though the partial .tmp file exists.
    if len(unknown) > len(candidates) / 2:
        print("too many domains could not be resolved, check the DNS setup", file=sys.stderr)
        try:
            temporary_path.unlink()
        except FileNotFoundError:
            pass
        return 1

    write_domains(temporary_path, dead)
    os.replace(temporary_path, output_path)
    print(f"wrote {len(dead)} domains to {output_path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Record the dead domains of a block list.")
    parser.add_argument(
        "--input",
        default=os.environ.get("CHECK_INPUT", "block"),
        help="domain list to check (default: block)",
    )
    parser.add_argument(
        "--output",
        default=os.environ.get("CHECK_OUTPUT", "deadblock"),
        help="file the dead domains are written to (default: deadblock)",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=int(os.environ.get("CHECK_CONCURRENCY", "400")),
        help="parallel lookups (default: 400 or $CHECK_CONCURRENCY)",
    )
    parser.add_argument("--timeout", type=float, default=5.0, help="per-query timeout in seconds (default: 5)")
    parser.add_argument("--tries", type=int, default=2, help="attempts per query (default: 2)")
    parser.add_argument(
        "--transport",
        choices=("auto", "https", "http", "udp", "doh"),
        default=os.environ.get("CHECK_TRANSPORT", "auto"),
        help="how to resolve names: auto, https (DNS over HTTPS), http (DNS over plain HTTP), "
        "udp (default: auto, i.e. HTTPS, then plain HTTP, then UDP)",
    )
    parser.add_argument(
        "--endpoints",
        default=os.environ.get("CHECK_ENDPOINTS", ""),
        help="comma separated DNS over HTTP(S) endpoint URLs, overrides the built-in list",
    )
    parser.add_argument(
        "--resolvers",
        default=os.environ.get("CHECK_RESOLVERS", "auto"),
        help="UDP resolvers: comma separated host or host:port list, 'system' or 'auto' "
        "(default: auto; e.g. 127.0.0.1:15353 for a local AdGuard Home). "
        "A single resolver requires --no-confirm",
    )
    parser.add_argument(
        "--min-overseas",
        type=int,
        default=int(os.environ.get("CHECK_MIN_OVERSEAS", "2")),
        help="minimum overseas resolvers in the selected pool (default: 2, aim for 3)",
    )
    parser.add_argument(
        "--min-china",
        type=int,
        default=int(os.environ.get("CHECK_MIN_CHINA", "2")),
        help="minimum China resolvers in the selected pool (default: 2, aim for 3)",
    )
    parser.add_argument(
        "--strict-resolvers",
        action="store_true",
        default=os.environ.get("CHECK_STRICT_RESOLVERS", "") not in ("", "0", "false"),
        help="fail instead of continuing when a pool is below the required mix or cannot confirm dead domains across regions",
    )
    parser.add_argument("--no-confirm", action="store_true", help="accept a dead candidate from one resolver (debugging; breaks independence)")
    parser.add_argument("--no-retry", action="store_true", help="do not retry names that could not be resolved")
    parser.add_argument(
        "--sinkhole-dead",
        action="store_true",
        default=os.environ.get("CHECK_SINKHOLE_DEAD", "") not in ("", "0", "false"),
        help="count names that only resolve to 0.0.0.0/loopback as dead",
    )
    parser.add_argument("--limit", type=int, default=0, help="only check the first N domains (debugging)")
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="ignore the existing output and rebuild it from the input list only",
    )
    parser.add_argument("--dry-run", action="store_true", help="print dead domains without writing the output file")
    args = parser.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
