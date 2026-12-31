"""Browser addresses, shared by the app and the dependency-free host scripts."""
import ipaddress
import re
from urllib.parse import urlsplit

DEFAULT_PORTS = {"http": 80, "https": 443}


def canonical(value):
    """Return an address exactly as browsers send it in the Origin header."""
    try:
        parsed = urlsplit(value)
        port, host = parsed.port, parsed.hostname or ""
        if ":" in host:
            address = ipaddress.IPv6Address(host)
            low = int(address) & 0xffffffff
            # Browsers write an embedded IPv4 address in hexadecimal; Python may not.
            host = "[" + ("::ffff:%x:%x" % (low >> 16, low & 0xffff) if address.ipv4_mapped else address.compressed) + "]"
        elif host.rstrip(".").rpartition(".")[2].isdigit():
            host = str(ipaddress.IPv4Address(host))
    except ValueError:
        raise ValueError("Check the IP address and port. An IPv6 address needs [brackets].") from None
    # The character set also rules out credentials, queries, fragments and wildcards.
    if (parsed.scheme not in DEFAULT_PORTS or not host or parsed.path not in ("", "/") or parsed.netloc.endswith(":")
            or port == 0 or not re.fullmatch(r"[A-Za-z0-9.:/\[\]_-]+", value)):
        raise ValueError("Use an exact http:// or https:// address, with no path, query or credentials.")
    return parsed.scheme + "://" + host + ("" if port in (None, DEFAULT_PORTS[parsed.scheme]) else ":" + str(port))


def listed(value):
    """Every address of a comma-separated setting. Errors give the position, never the text."""
    found = []
    for number, item in enumerate(value.split(","), 1):
        if item.strip():
            try:
                found.append(canonical(item.strip()))
            except ValueError as error:
                raise ValueError("Address " + str(number) + ": " + str(error)) from None
    if not found:
        raise ValueError("Enter at least one address.")
    return found
