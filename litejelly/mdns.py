"""Pure-Python RFC 6762 mDNS responder for stable ``.local`` LAN URLs.

Starts and stops with the LiteJelly server so client browsers on Wi-Fi can
keep a single origin (e.g., ``http://litejelly.local:8000``) even when DHCP
assigns a new IP address to the host or Termux device after reconnects.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
import struct
import threading
import time
from typing import Callable

log = logging.getLogger("litejelly.mdns")

MDNS_ADDR = "224.0.0.251"
MDNS_PORT = 5353
# Long enough that a client rarely has to ask; IP changes are pushed at once with
# cache-flush and a goodbye is sent on stop, so a stale address does not linger.
MDNS_TTL = 300
# Re-announced before caches expire, because an Android host (Termux) can miss
# incoming queries while Wi-Fi power saving filters multicast; sending still works.
ANNOUNCE_INTERVAL = 60.0
# RFC 6762 §6.7: replies to one-shot (legacy unicast) resolvers use a short TTL.
LEGACY_UNICAST_TTL = 10

_TYPE_A = 1
_TYPE_AAAA = 28
_TYPE_NSEC = 47
_TYPE_ANY = 255
_CLASS_IN = 1
_CLASS_CACHE_FLUSH = 0x8001


def sanitize_mdns_label(server_name: str) -> str:
    """Convert a configured server name into a valid RFC 1035 ``.local`` label."""
    slug = re.sub(r"[^a-z0-9]+", "-", str(server_name or "").strip().lower()).strip("-")
    if not slug:
        return "litejelly"
    return slug[:63].strip("-") or "litejelly"


def encode_dns_name(fqdn: str) -> bytes:
    """Encode ``litejelly.local`` into DNS wire-format length-prefixed labels."""
    parts = [p.encode("ascii", errors="ignore")[:63] for p in fqdn.strip(".").split(".") if p]
    return b"".join(bytes([len(p)]) + p for p in parts) + b"\x00"


def decode_dns_name(packet: bytes, offset: int) -> tuple[str, int]:
    """Safely decode a DNS domain name supporting pointer compression."""
    labels: list[str] = []
    seen_offsets: set[int] = set()
    pos = offset
    end_pos = -1
    total = len(packet)

    for _ in range(128):
        if pos >= total:
            raise ValueError("Truncated DNS name")
        length = packet[pos]
        if length == 0:
            if end_pos == -1:
                end_pos = pos + 1
            break
        if (length & 0xC0) == 0xC0:
            if pos + 1 >= total:
                raise ValueError("Truncated DNS pointer")
            ptr = ((length & 0x3F) << 8) | packet[pos + 1]
            if ptr >= total or ptr in seen_offsets:
                raise ValueError("Invalid or cyclic DNS pointer")
            seen_offsets.add(ptr)
            if end_pos == -1:
                end_pos = pos + 2
            pos = ptr
            continue
        if length > 63 or pos + 1 + length > total:
            raise ValueError("Invalid DNS label length")
        raw = packet[pos + 1 : pos + 1 + length]
        labels.append(raw.decode("utf-8", errors="replace"))
        pos += 1 + length
    else:
        raise ValueError("Excessive DNS label hops")

    if end_pos == -1:
        end_pos = pos + 1
    return ".".join(labels).lower(), end_pos


def parse_mdns_queries(packet: bytes) -> list[tuple[str, int, int]]:
    """Extract ``(qname_lower, qtype, qclass)`` questions from a raw mDNS query."""
    return parse_mdns_packet(packet)[1]


def parse_mdns_packet(packet: bytes) -> tuple[int, list[tuple[str, int, int]]]:
    """Return the query id and ``(qname_lower, qtype, qclass)`` questions of an mDNS query."""
    if len(packet) < 12:
        return 0, []
    qid, flags, qdcount, _ancount, _nscount, _arcount = struct.unpack("!HHHHHH", packet[:12])
    # Ignore responses (QR=1) and non-standard opcodes.
    if (flags & 0x8000) != 0 or ((flags >> 11) & 0xF) != 0:
        return qid, []

    offset = 12
    questions: list[tuple[str, int, int]] = []
    for _ in range(min(qdcount, 32)):
        try:
            qname, offset = decode_dns_name(packet, offset)
            if offset + 4 > len(packet):
                break
            qtype, qclass = struct.unpack("!HH", packet[offset : offset + 4])
            offset += 4
            questions.append((qname.rstrip("."), qtype, qclass))
        except ValueError:
            break
    return qid, questions


def _valid_ipv4(addresses: list[str]) -> list[bytes]:
    out: list[bytes] = []
    seen: set[str] = set()
    for raw_ip in addresses:
        text = str(raw_ip or "").strip()
        if not text or text in seen:
            continue
        try:
            ip_obj = ipaddress.IPv4Address(text)
        except ipaddress.AddressValueError:
            continue
        if ip_obj.is_loopback or ip_obj.is_multicast:
            continue
        seen.add(text)
        out.append(ip_obj.packed)
    return out


def _nsec_only_a(name_wire: bytes, rclass: int, ttl: int) -> bytes:
    """NSEC saying this name has an A record and nothing else (RFC 6762 §6.1)."""
    # Next-name is the name itself; type bitmap window 0, one byte, bit for type 1 (A).
    rdata = name_wire + bytes([0, 1, 0x40])
    return name_wire + struct.pack("!HHIH", _TYPE_NSEC, rclass, ttl, len(rdata)) + rdata


def build_mdns_response(
    hostname: str,
    ipv4_addresses: list[str],
    *,
    ttl: int = MDNS_TTL,
    query_id: int = 0,
    question: tuple[int, int] | None = None,
    legacy: bool = False,
    negative_aaaa: bool = False,
) -> bytes:
    """Build an authoritative RFC 6762 response for ``hostname``.

    ``question`` (qtype, qclass) is echoed for legacy unicast replies, which also
    get the query id, a short TTL and no cache-flush bit (RFC 6762 §6.7) because
    one-shot resolvers match replies on the id and question. ``negative_aaaa``
    answers an IPv6 question with an NSEC record, so resolvers stop waiting for
    an AAAA record that does not exist and use the A records sent alongside.
    """
    valid_ips = _valid_ipv4(ipv4_addresses)
    if not valid_ips:
        return b""

    ttl = max(0, int(ttl))
    rclass = _CLASS_CACHE_FLUSH
    if legacy:
        ttl = min(ttl, LEGACY_UNICAST_TTL)
        rclass = _CLASS_IN
    name_wire = encode_dns_name(hostname)
    a_records = [
        name_wire + struct.pack("!HHIH", _TYPE_A, rclass, ttl, 4) + packed_ip
        for packed_ip in valid_ips
    ]
    nsec = _nsec_only_a(name_wire, rclass, ttl)

    if negative_aaaa:
        answers, additional = [nsec], a_records
    else:
        # The NSEC in Additional lets a resolver that also asked for AAAA stop at once.
        answers, additional = a_records, [nsec]

    questions = b""
    if legacy and question is not None:
        qtype, qclass = question
        questions = name_wire + struct.pack("!HH", qtype & 0xFFFF, qclass & 0x7FFF)

    header = struct.pack(
        "!HHHHHH",
        query_id & 0xFFFF if legacy else 0,
        0x8400,
        1 if questions else 0,
        len(answers),
        0,
        len(additional),
    )
    return header + questions + b"".join(answers) + b"".join(additional)


def _local_ip_for_peer(peer_ip: str) -> str:
    """Zero-packet kernel routing lookup returning our local IP reaching ``peer_ip``."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((peer_ip, MDNS_PORT))
            addr = s.getsockname()[0]
            ip_obj = ipaddress.IPv4Address(addr)
            if not ip_obj.is_loopback and not ip_obj.is_multicast and not ip_obj.is_unspecified:
                return str(ip_obj)
    except (OSError, ipaddress.AddressValueError):
        pass
    return ""


def _best_ips_for_peer(peer_ip: str, candidate_ips: list[str]) -> list[str]:
    """Choose interface IPs on the same subnet as ``peer_ip`` first (for hotspot/multi-NIC)."""
    if not candidate_ips:
        return []
    try:
        peer_int = int(ipaddress.IPv4Address(peer_ip))
    except ipaddress.AddressValueError:
        return list(candidate_ips)

    same_24: list[str] = []
    same_16: list[str] = []
    for raw in candidate_ips:
        try:
            cand_int = int(ipaddress.IPv4Address(raw))
        except ipaddress.AddressValueError:
            continue
        if (peer_int & 0xFFFFFF00) == (cand_int & 0xFFFFFF00):
            same_24.append(raw)
        elif (peer_int & 0xFFFF0000) == (cand_int & 0xFFFF0000):
            same_16.append(raw)
    if same_24:
        return same_24
    if same_16:
        return same_16
    return list(candidate_ips[:1])


class MdnsResponder:
    """Lifecycle-managed daemon advertising ``<label>.local`` for active LAN IPs."""

    def __init__(self, ip_provider: Callable[[], list[str]] | None = None) -> None:
        self._ip_provider = ip_provider
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sock: socket.socket | None = None

        self._enabled = False
        self._active = False
        self._hostname = "litejelly.local"
        self._port = 8000
        self._host = "0.0.0.0"
        self._scheme = "http"
        self._error = ""
        self._last_ips: list[str] = []
        self._joined_ips: set[str] = set()
        # Diagnostics shown on the admin Status page.
        self._queries = 0
        self._last_query_at = 0.0
        self._last_query_from = ""
        self._last_announce_at = 0.0

    def _current_ips(self) -> list[str]:
        if self._ip_provider is None:
            return []
        try:
            ips = list(self._ip_provider() or [])
        except Exception:
            return []
        out: list[str] = []
        for ip in ips:
            try:
                addr = ipaddress.IPv4Address(str(ip).strip())
            except ipaddress.AddressValueError:
                continue
            if not addr.is_loopback and not addr.is_multicast:
                text = str(addr)
                if text not in out:
                    out.append(text)
        return out

    def status(self) -> dict:
        with self._lock:
            return {
                "enabled": self._enabled,
                "active": self._active,
                "hostname": self._hostname,
                "url": f"{self._scheme}://{self._hostname}:{self._port}" if self._port else f"{self._scheme}://{self._hostname}",
                "ips": list(self._last_ips),
                "error": self._error,
                "queries": self._queries,
                "last_query_age": round(time.time() - self._last_query_at) if self._last_query_at else None,
                "last_query_from": self._last_query_from,
                "last_announce_age": round(time.time() - self._last_announce_at) if self._last_announce_at else None,
            }

    @staticmethod
    def _is_loopback_bind(host: str) -> bool:
        norm = str(host or "").strip().lower().strip("[]")
        if not norm:
            return False
        if norm == "localhost":
            return True
        try:
            return ipaddress.ip_address(norm).is_loopback
        except ValueError:
            return False

    def start(self, *, server_name: str, port: int, host: str, enabled: bool = True, scheme: str = "http") -> None:
        with self._lock:
            self.stop()
            self._enabled = bool(enabled)
            self._hostname = f"{sanitize_mdns_label(server_name)}.local"
            self._port = int(port or 0)
            self._host = str(host or "0.0.0.0")
            self._scheme = "https" if str(scheme or "").lower() == "https" else "http"
            self._error = ""
            self._active = False
            self._last_ips = self._current_ips()

            if not self._enabled or self._port <= 0 or self._is_loopback_bind(self._host):
                return

            try:
                sock = self._open_multicast_socket()
            except OSError as exc:
                self._error = str(exc)
                log.info("mDNS (.local) responder unavailable (%s): %s", self._hostname, exc)
                return

            self._sock = sock
            self._active = True
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._serve_loop,
                name="litejelly-mdns",
                daemon=True,
            )
            self._thread.start()
            log.info("mDNS responder active: %s://%s:%d -> %s",
                     self._scheme, self._hostname, self._port, ", ".join(self._last_ips) or "pending IP")

    def reconfigure(self, *, server_name: str, port: int, host: str, enabled: bool = True, scheme: str = "http") -> None:
        next_host = f"{sanitize_mdns_label(server_name)}.local"
        next_scheme = "https" if str(scheme or "").lower() == "https" else "http"
        with self._lock:
            same = (
                self._enabled == bool(enabled)
                and self._hostname == next_host
                and self._port == int(port or 0)
                and self._host == str(host or "0.0.0.0")
                and self._scheme == next_scheme
            )
        if not same:
            self.start(server_name=server_name, port=port, host=host, enabled=enabled, scheme=next_scheme)

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            sock = self._sock
            thread = self._thread
            hostname = self._hostname
            ips = list(self._last_ips)
            self._sock = None
            self._thread = None
            self._active = False

        if sock is not None:
            if ips:
                sent_per_if = False
                if hasattr(sock, "setsockopt"):
                    for ip in ips:
                        goodbye = build_mdns_response(hostname, [ip], ttl=0)
                        if not goodbye:
                            continue
                        try:
                            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                            sock.sendto(goodbye, (MDNS_ADDR, MDNS_PORT))
                            sent_per_if = True
                        except OSError:
                            pass
                if not sent_per_if:
                    try:
                        goodbye = build_mdns_response(hostname, ips, ttl=0)
                        if goodbye:
                            sock.sendto(goodbye, (MDNS_ADDR, MDNS_PORT))
                    except OSError:
                        pass
            try:
                sock.close()
            except OSError:
                pass

        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def _open_multicast_socket(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            sock.bind(("", MDNS_PORT))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
            mreq = struct.pack("=4s4s", socket.inet_aton(MDNS_ADDR), socket.inet_aton("0.0.0.0"))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            sock.settimeout(1.0)
            self._joined_ips = {"0.0.0.0"}
            self._sync_memberships(sock, self._last_ips)
            return sock
        except BaseException:
            sock.close()
            raise

    def _sync_memberships(self, sock: socket.socket, ips: list[str]) -> None:
        """Join 224.0.0.251 on every interface IP (hotspot, Wi-Fi, Ethernet)."""
        if not hasattr(sock, "setsockopt"):
            return
        with self._lock:
            for ip in ips:
                if ip in self._joined_ips:
                    continue
                try:
                    mreq = struct.pack("=4s4s", socket.inet_aton(MDNS_ADDR), socket.inet_aton(ip))
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                    self._joined_ips.add(ip)
                except OSError:
                    pass

    def _announce(self, sock: socket.socket, ips: list[str], target: tuple[str, int] | None = None,
                  query_id: int = 0, *, question: tuple[int, int] | None = None,
                  legacy: bool = False, negative_aaaa: bool = False) -> None:
        if not ips:
            return
        if target is not None:
            matched = _best_ips_for_peer(target[0], ips)
            payload = build_mdns_response(
                self._hostname, matched, ttl=MDNS_TTL, query_id=query_id,
                question=question, legacy=legacy, negative_aaaa=negative_aaaa,
            )
            if payload:
                try:
                    sock.sendto(payload, target)
                except OSError:
                    pass
            return
        with self._lock:
            self._last_announce_at = time.time()

        # Multicast per-interface so hotspot clients only receive hotspot IP
        # and Wi-Fi clients receive the Wi-Fi IP cleanly.
        sent_per_if = False
        if hasattr(sock, "setsockopt"):
            for ip in ips:
                payload = build_mdns_response(self._hostname, [ip], ttl=MDNS_TTL, negative_aaaa=negative_aaaa)
                if not payload:
                    continue
                try:
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                    sock.sendto(payload, (MDNS_ADDR, MDNS_PORT))
                    sent_per_if = True
                except OSError:
                    pass
        if not sent_per_if:
            payload = build_mdns_response(self._hostname, ips, ttl=MDNS_TTL, negative_aaaa=negative_aaaa)
            if payload:
                try:
                    sock.sendto(payload, (MDNS_ADDR, MDNS_PORT))
                except OSError:
                    pass

    def _serve_loop(self) -> None:
        with self._lock:
            sock = self._sock
            initial_ips = list(self._last_ips)
        if sock is None:
            return
        # Burst announcement twice on startup
        self._announce(sock, initial_ips)
        if not self._stop.wait(0.6):
            fresh_ips = self._current_ips()
            with self._lock:
                self._last_ips = fresh_ips
            self._sync_memberships(sock, fresh_ips)
            self._announce(sock, fresh_ips)

        last_ip_check = time.monotonic()
        last_announce = last_ip_check
        while not self._stop.is_set():
            now = time.monotonic()
            if (now - last_ip_check) >= 3.0:
                last_ip_check = now
                fresh_ips = self._current_ips()
                self._sync_memberships(sock, fresh_ips)
                with self._lock:
                    changed = fresh_ips != self._last_ips
                    if changed:
                        self._last_ips = list(fresh_ips)
                if changed:
                    log.info("mDNS detected LAN IP change -> %s", ", ".join(fresh_ips) or "none")
                    self._announce(sock, fresh_ips)
                    last_announce = now
            if (now - last_announce) >= ANNOUNCE_INTERVAL:
                last_announce = now
                with self._lock:
                    cur_ips = list(self._last_ips)
                self._announce(sock, cur_ips)

            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break

            query_id, questions = parse_mdns_packet(data)
            with self._lock:
                hostname = self._hostname
            ours = [(qtype, qclass) for qname, qtype, qclass in questions
                    if qname == hostname and qtype in (_TYPE_A, _TYPE_AAAA, _TYPE_ANY)]
            if not ours:
                continue

            ips = self._current_ips()
            peer_local = _local_ip_for_peer(addr[0])
            if peer_local and peer_local not in ips:
                ips.insert(0, peer_local)
            with self._lock:
                self._queries += 1
                self._last_query_at = time.time()
                self._last_query_from = str(addr[0])
                self._last_ips = list(ips)
            self._sync_memberships(sock, ips)

            # Only IPv6 was asked for: answer "no AAAA" with the A records alongside.
            only_aaaa = all(qtype == _TYPE_AAAA for qtype, _ in ours)
            legacy = addr[1] != MDNS_PORT
            if legacy:
                # One-shot resolvers listen only on their own port and match the id and question.
                self._announce(sock, ips, target=addr, query_id=query_id, question=ours[0],
                               legacy=True, negative_aaaa=only_aaaa)
                continue
            if any(qclass & 0x8000 for _, qclass in ours):
                self._announce(sock, ips, target=addr, negative_aaaa=only_aaaa)
            best = [peer_local] if peer_local else _best_ips_for_peer(addr[0], ips)
            self._announce(sock, best or ips, negative_aaaa=only_aaaa)
            last_announce = time.monotonic()
