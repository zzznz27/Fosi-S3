"""Read-only S3 discovery and status check, independent of Home Assistant."""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import logging
import sys
import time
import types
from pathlib import Path

import aiohttp

# Import the shipped nSDK modules without loading HA or putting select.py
# directly on sys.path (which would shadow the standard library).
package = types.ModuleType("fosi_audio")
package.__path__ = [
    str(Path(__file__).resolve().parents[1] / "custom_components" / "fosi_audio")
]
sys.modules["fosi_audio"] = package

from fosi_audio.api import NsdkClient, NsdkError, NsdkPathError  # noqa: E402
from fosi_audio.const import POLL_PATHS, VOLUME_MAP_PATH  # noqa: E402
from fosi_audio.values import valid_value, volume_curve  # noqa: E402

LOG = logging.getLogger("check_s3")
SERVICE = "_googlecast._tcp.local."


def local_address(host: str) -> str:
    ip = ipaddress.IPv4Address(host)
    if not ip.is_private or ip.is_unspecified or ip.is_reserved:
        raise ValueError("Specify a local IPv4 address")
    return str(ip)


async def discover(seconds: float) -> list[str]:
    """Match the integration's Cast model filter, then verify via HTTP."""
    from zeroconf import IPVersion, ServiceStateChange
    from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

    names = set()

    def change(zeroconf, service_type, name, state_change):
        if state_change == ServiceStateChange.Removed:
            names.discard(name)
        else:
            names.add(name)

    async def resolve(name):
        info = AsyncServiceInfo(SERVICE, name)
        if not await info.async_request(zc.zeroconf, 2000):
            return []
        model = (info.properties.get(b"md") or b"").lower()
        if not model.startswith((b"s3", b"s5")):
            return []
        return info.parsed_addresses(IPVersion.V4Only)

    async with AsyncZeroconf(ip_version=IPVersion.V4Only) as zc:
        browser = AsyncServiceBrowser(zc.zeroconf, SERVICE, handlers=[change])
        try:
            await asyncio.sleep(seconds)
            results = await asyncio.gather(*(resolve(n) for n in names))
        finally:
            await browser.async_cancel()
    return sorted({local_address(ip) for group in results for ip in group})


async def check(host: str, session: aiohttp.ClientSession, cycles: int) -> bool:
    client = NsdkClient(host, session)
    try:
        identity = await client.async_verify()
    except NsdkError as exc:
        LOG.error("Identity check failed (%s)", type(exc).__name__)
        return False
    LOG.info("Verified %s at %s", identity.get("model") or "StreamSDK", host)
    missing = set()
    healthy = True
    for i in range(cycles):
        if i:
            await asyncio.sleep(5)
        valid = 0
        start = time.monotonic()
        try:
            async with asyncio.timeout(20):
                for key, path in {**POLL_PATHS, "volume_map": VOLUME_MAP_PATH}.items():
                    if path in missing:
                        continue
                    try:
                        value = await client.read(path)
                    except NsdkPathError:
                        missing.add(path)
                        LOG.info("%s unsupported", key)
                        continue
                    except NsdkError as exc:
                        LOG.warning("%s failed (%s)", key, type(exc).__name__)
                        healthy = False
                        continue
                    if key == "volume_map":
                        ok = bool(volume_curve(value))
                    else:
                        ok = valid_value(key, value)
                    if not ok:
                        LOG.warning(
                            "%s invalid type/value (%s)", key, type(value).__name__
                        )
                        healthy = False
                    elif key != "volume_map":
                        valid += 1
                    LOG.debug("%s %s", key, type(value).__name__)
        except TimeoutError:
            LOG.warning("Poll exceeded 20 seconds")
            healthy = False
        LOG.info(
            "Cycle %d: %d valid state values, %d absent paths, %.2fs",
            i + 1,
            valid,
            len(missing),
            time.monotonic() - start,
        )
        if not valid:
            return False
    return healthy


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "host",
        nargs="?",
        type=local_address,
        help="Local IPv4 address. Omit to discover via Cast mDNS.",
    )
    parser.add_argument(
        "--cycles",
        type=int,
        default=1,
        help="Number of sequential read cycles, 1–20 (default 1)",
    )
    parser.add_argument("--verbose", action="store_true", help="Show node types")
    args = parser.parse_args()
    if not 1 <= args.cycles <= 20:
        parser.error("--cycles must be between 1 and 20")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if args.verbose:
        LOG.setLevel(logging.DEBUG)
    if args.host:
        host = args.host
    else:
        hosts = await discover(5)
        if len(hosts) != 1:
            LOG.error(
                "Found %d candidates. Specify the device IP. %s",
                len(hosts),
                ", ".join(hosts),
            )
            return 2
        host = hosts[0]
    async with aiohttp.ClientSession() as session:
        return 0 if await check(host, session, args.cycles) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
