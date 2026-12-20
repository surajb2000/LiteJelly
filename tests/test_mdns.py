"""Unit tests for litejelly.mdns RFC 6762 .local responder."""

from __future__ import annotations

import socket
import struct
import subprocess
import unittest
from unittest.mock import patch

from litejelly.admin_routes import get_local_ips
from litejelly.mdns import (
    MDNS_ADDR,
    MDNS_PORT,
    MDNS_TTL,
    MdnsResponder,
    _best_ips_for_peer,
    build_mdns_response,
    decode_dns_name,
    encode_dns_name,
    parse_mdns_queries,
    sanitize_mdns_label,
)


def _make_query(qname: str, qtype: int = 1, qclass: int = 1, *, flags: int = 0x0000) -> bytes:
    header = struct.pack("!HHHHHH", 0x1234, flags, 1, 0, 0, 0)
    return header + encode_dns_name(qname) + struct.pack("!HH", qtype, qclass)


class MdnsPacketTests(unittest.TestCase):
    def test_sanitize_label_and_name_encoding(self):
        self.assertEqual(sanitize_mdns_label("LiteJelly"), "litejelly")
        self.assertEqual(sanitize_mdns_label("Suraj's Home Server!"), "suraj-s-home-server")
        self.assertEqual(sanitize_mdns_label("   "), "litejelly")
        self.assertEqual(len(sanitize_mdns_label("x" * 100)), 63)

        wire = encode_dns_name("litejelly.local")
        decoded, end = decode_dns_name(wire, 0)
        self.assertEqual(decoded, "litejelly.local")
        self.assertEqual(end, len(wire))

    def test_decode_rejects_pointer_cycles(self):
        bad = b"\xc0\x00"  # points straight to offset 0
        with self.assertRaises(ValueError):
            decode_dns_name(bad, 0)

    def test_parse_queries_and_build_a_record_response(self):
        pkt = _make_query("LiteJelly.local", qtype=1, qclass=0x8001)
        qs = parse_mdns_queries(pkt)
        self.assertEqual(qs, [("litejelly.local", 1, 0x8001)])

        # Ignore responses (QR=1)
        resp_pkt = _make_query("litejelly.local", flags=0x8400)
        self.assertEqual(parse_mdns_queries(resp_pkt), [])

        reply = build_mdns_response("litejelly.local", ["192.168.88.7", "127.0.0.1", "invalid"], ttl=120)
        self.assertGreater(len(reply), 20)
        qid, flags, qd, an, ns, ar = struct.unpack("!HHHHHH", reply[:12])
        # One A answer plus an NSEC in Additional saying there is no AAAA.
        self.assertEqual((qid, flags, qd, an, ns, ar), (0, 0x8400, 0, 1, 0, 1))
        name, pos = decode_dns_name(reply, 12)
        self.assertEqual(name, "litejelly.local")
        rtype, rclass, rttl, rdlen = struct.unpack("!HHIH", reply[pos : pos + 10])
        self.assertEqual((rtype, rclass, rttl, rdlen), (1, 0x8001, 120, 4))
        self.assertEqual(socket.inet_ntoa(reply[pos + 10 : pos + 14]), "192.168.88.7")

    def test_legacy_unicast_reply_echoes_id_and_question_with_short_ttl(self):
        reply = build_mdns_response("litejelly.local", ["192.168.88.7"], ttl=300,
                                    query_id=0x4242, question=(1, 1), legacy=True)
        qid, _flags, qd, an, _ns, _ar = struct.unpack("!HHHHHH", reply[:12])
        self.assertEqual((qid, qd, an), (0x4242, 1, 1))
        name, pos = decode_dns_name(reply, 12)
        self.assertEqual(name, "litejelly.local")
        self.assertEqual(struct.unpack("!HH", reply[pos:pos + 4]), (1, 1))
        _n, pos = decode_dns_name(reply, pos + 4)
        rtype, rclass, rttl, _len = struct.unpack("!HHIH", reply[pos:pos + 10])
        # No cache-flush bit and at most 10 s, as RFC 6762 §6.7 requires.
        self.assertEqual((rtype, rclass, rttl), (1, 1, 10))

    def test_ipv6_question_gets_nsec_answer_and_a_records_alongside(self):
        reply = build_mdns_response("litejelly.local", ["192.168.88.7"], negative_aaaa=True)
        _qid, _flags, qd, an, _ns, ar = struct.unpack("!HHHHHH", reply[:12])
        self.assertEqual((qd, an, ar), (0, 1, 1))
        _n, pos = decode_dns_name(reply, 12)
        rtype, _rclass, _ttl, rdlen = struct.unpack("!HHIH", reply[pos:pos + 10])
        self.assertEqual(rtype, 47)
        rdata = reply[pos + 10:pos + 10 + rdlen]
        self.assertEqual(rdata[-3:], bytes([0, 1, 0x40]))  # only type A exists
        _n, pos = decode_dns_name(reply, pos + 10 + rdlen)
        self.assertEqual(struct.unpack("!H", reply[pos:pos + 2])[0], 1)

    def test_empty_response_when_only_loopback(self):
        self.assertEqual(build_mdns_response("litejelly.local", ["127.0.0.1"]), b"")


class MdnsResponderLifecycleTests(unittest.TestCase):
    def test_skips_socket_when_disabled_or_loopback_and_degrades_on_permission_error(self):
        resp = MdnsResponder(ip_provider=lambda: ["192.168.88.7"])
        resp.start(server_name="LiteJelly", port=8000, host="127.0.0.1", enabled=True)
        self.assertFalse(resp.status()["active"])

        resp.start(server_name="LiteJelly", port=8000, host="0.0.0.0", enabled=False)
        self.assertFalse(resp.status()["active"])

        with patch.object(MdnsResponder, "_open_multicast_socket", side_effect=PermissionError("Operation not permitted")):
            resp.start(server_name="My Media", port=8000, host="0.0.0.0", enabled=True)
            st = resp.status()
            self.assertFalse(st["active"])
            self.assertEqual(st["hostname"], "my-media.local")
            self.assertIn("Operation not permitted", st["error"])

    def test_responds_to_queries_ip_changes_and_sends_goodbye_on_stop(self):
        sent: list[tuple[bytes, tuple[str, int]]] = []
        current_ips = ["192.168.88.7"]
        incoming = [
            (_make_query("my-home.local", qtype=1, qclass=0x8001), ("192.168.88.50", 5353)),
            (_make_query("other.local", qtype=1, qclass=1), ("192.168.88.51", 5353)),
        ]

        class _FakeSock:
            def recvfrom(self, _n):
                if incoming:
                    return incoming.pop(0)
                raise socket.timeout()

            def sendto(self, data, addr):
                sent.append((data, addr))
                return len(data)

            def close(self):
                return None

        resp = MdnsResponder(ip_provider=lambda: list(current_ips))
        with patch.object(MdnsResponder, "_open_multicast_socket", return_value=_FakeSock()):
            resp.start(server_name="My Home", port=8000, host="0.0.0.0", enabled=True)
            self.assertTrue(resp.status()["active"])
            self.assertEqual(resp.status()["url"], "http://my-home.local:8000")
            # Let daemon process queued query + announcement
            import time as _t
            deadline = _t.monotonic() + 2.0
            while len(sent) < 2 and _t.monotonic() < deadline:
                _t.sleep(0.02)
            resp.stop()

        # Startup multicast + unicast reply to .50 + goodbye TTL=0
        addrs = [addr for _, addr in sent]
        self.assertIn((MDNS_ADDR, MDNS_PORT), addrs)
        self.assertIn(("192.168.88.50", 5353), addrs)
        last_pkt = sent[-1][0]
        _n, end = decode_dns_name(last_pkt, 12)
        _t, _c, last_ttl, _l = struct.unpack("!HHIH", last_pkt[end : end + 10])
        self.assertEqual(last_ttl, 0)
        self.assertFalse(resp.status()["active"])

    def test_answers_one_shot_resolvers_directly_reannounces_and_counts_queries(self):
        sent: list[tuple[bytes, tuple[str, int]]] = []
        incoming = [
            (_make_query("my-home.local", qtype=28, qclass=1), ("192.168.88.60", 53001)),
        ]

        class _FakeSock:
            def recvfrom(self, _n):
                if incoming:
                    return incoming.pop(0)
                import time as _t
                _t.sleep(0.01)
                raise socket.timeout()

            def sendto(self, data, addr):
                sent.append((data, addr))
                return len(data)

            def close(self):
                return None

        resp = MdnsResponder(ip_provider=lambda: ["192.168.88.7"])
        with patch.object(MdnsResponder, "_open_multicast_socket", return_value=_FakeSock()), \
                patch("litejelly.mdns.ANNOUNCE_INTERVAL", 0.05):
            resp.start(server_name="My Home", port=8000, host="0.0.0.0", enabled=True)
            import time as _t
            deadline = _t.monotonic() + 3.0
            while _t.monotonic() < deadline:
                direct = [d for d, a in sent if a == ("192.168.88.60", 53001)]
                multicast = [d for d, a in sent if a == (MDNS_ADDR, MDNS_PORT)]
                if direct and len(multicast) >= 4:
                    break
                _t.sleep(0.02)
            status = resp.status()
            resp.stop()

        direct = [d for d, a in sent if a == ("192.168.88.60", 53001)]
        self.assertEqual(len(direct), 1)
        self.assertEqual(struct.unpack("!H", direct[0][:2])[0], 0x1234)  # query id echoed
        # Startup burst (2) plus periodic re-announcements.
        self.assertGreaterEqual(len([1 for _d, a in sent if a == (MDNS_ADDR, MDNS_PORT)]), 4)
        self.assertEqual(status["queries"], 1)
        self.assertEqual(status["last_query_from"], "192.168.88.60")

    def test_hotspot_and_multi_interface_subnet_matching(self):
        self.assertEqual(
            _best_ips_for_peer("192.168.43.112", ["10.99.88.1", "192.168.43.1", "192.168.88.7"]),
            ["192.168.43.1"],
        )
        ip_out = (
            "1: lo    inet 127.0.0.1/8 scope host lo\n"
            "12: rmnet_data0    inet 10.123.45.6/30 scope global rmnet_data0\n"
            "24: wlan1    inet 192.168.43.1/24 brd 192.168.43.255 scope global wlan1\n"
        )
        fake_proc = subprocess.CompletedProcess(args=["ip"], returncode=0, stdout=ip_out, stderr="")
        with patch("litejelly.admin_routes.os.name", "posix"), \
             patch("litejelly.admin_routes.shutil.which", return_value="/bin/ip"), \
             patch("litejelly.admin_routes.subprocess.run", return_value=fake_proc):
            ips = get_local_ips()
        self.assertIn("192.168.43.1", ips)
        self.assertIn("10.123.45.6", ips)
        self.assertEqual(ips[0], "192.168.43.1")

    def test_stop_sends_goodbye_per_interface(self):
        import socket

        if_ips = []
        sent = []

        class _MultiSock:
            def setsockopt(self, level, optname, value):
                if level == socket.IPPROTO_IP and optname == socket.IP_MULTICAST_IF:
                    if_ips.append(socket.inet_ntoa(value))

            def sendto(self, data, addr):
                sent.append((data, addr))

            def close(self):
                pass

        responder = MdnsResponder(ip_provider=lambda: ["192.168.88.7", "192.168.43.1"])
        responder._sock = _MultiSock()
        responder._hostname = "litejelly.local"
        responder._last_ips = ["192.168.88.7", "192.168.43.1"]
        responder.stop()
        self.assertEqual(if_ips, ["192.168.88.7", "192.168.43.1"])
        self.assertEqual(len(sent), 2)
        self.assertTrue(all(addr == (MDNS_ADDR, MDNS_PORT) for _d, addr in sent))


if __name__ == "__main__":
    unittest.main()
