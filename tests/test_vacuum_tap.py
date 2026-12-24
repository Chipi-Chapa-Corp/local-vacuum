import gzip
import json
import socket
import ssl
import struct
import tempfile
import threading
import unittest
from pathlib import Path

from cryptography import x509

from app.vacuum_tap import (
    CA_MODE,
    CertAuthority,
    TapState,
    arp_reply,
    build_nft_rules,
    consume_http_messages,
    extract_map_payloads_from_http,
    is_host_pinned,
    parse_dns_query,
    parse_http_messages,
    parse_tls_client_hello,
    reassert_needed,
)


def _sample_lay_bin(width: int = 32, height: int = 32) -> bytes:
    pixels = bytearray(width * height)
    for y in range(4, 28):
        for x in range(4, 28):
            pixels[y * width + x] = (1 << 2) | 0
    for x in range(4, 28):
        pixels[4 * width + x] = 1
        pixels[27 * width + x] = 1
    header = struct.pack(">BHBHHhhHhhIH", 1, 1, 1, width, height, -100, 100, 5, 16, 16, len(pixels), 0)
    return header + bytes(pixels)


def _sample_rou_bin() -> bytes:
    pts = b"".join(struct.pack(">hh", x * 20, y * 20) for x, y in [(0, 0), (1, 0), (2, 0), (3, 1)])
    return struct.pack(">BHBBIHH", 1, 1, 1, 0, 4, 0, 0) + pts


class VacuumTapTests(unittest.TestCase):
    def test_arp_restore_uses_local_eth_src_never_spoofing_router_mac(self) -> None:
        local_mac = bytes.fromhex("020000000001")
        gw_mac = bytes.fromhex("020000000002")
        silly_mac = bytes.fromhex("020000000003")
        frame = arp_reply(gw_mac, "192.0.2.1", silly_mac, "192.0.2.50", eth_src=local_mac)
        self.assertEqual(frame[0:6], silly_mac)
        self.assertEqual(frame[6:12], local_mac)
        self.assertEqual(frame[22:28], gw_mac)
        self.assertEqual(frame[32:38], silly_mac)

    def test_reassert_only_triggers_for_target_or_gateway(self) -> None:
        silly_mac = bytes.fromhex("020000000003")
        gw_mac = bytes.fromhex("020000000002")
        other_mac = bytes.fromhex("0200000000ff")
        gw_ip_b = bytes([192, 0, 2, 1])

        silly_req = (
            b"\xff" * 6 + silly_mac + b"\x08\x06"
            + struct.pack("!HHBBH", 1, 0x0800, 6, 4, 1)
            + silly_mac + bytes([192, 0, 2, 50]) + b"\x00" * 6 + gw_ip_b
        )
        other_req = (
            b"\xff" * 6 + other_mac + b"\x08\x06"
            + struct.pack("!HHBBH", 1, 0x0800, 6, 4, 1)
            + other_mac + bytes([192, 0, 2, 99]) + b"\x00" * 6 + gw_ip_b
        )
        self.assertTrue(reassert_needed(silly_req, target_mac=silly_mac, gateway_ip_b=gw_ip_b, gateway_mac=gw_mac))
        self.assertFalse(reassert_needed(other_req, target_mac=silly_mac, gateway_ip_b=gw_ip_b, gateway_mac=gw_mac))

    def test_nft_rules_strictly_scoped_to_single_device_and_non_lan(self) -> None:
        rules = build_nft_rules(
            table="local_vacuum_tap",
            interface="eth0",
            target_mac="02:00:00:00:00:03",
            target_ip="192.0.2.50",
            lan_cidr="192.0.2.0/24",
            local_ip="192.0.2.10",
            tcp_port=19443,
            dns_port=19053,
            ntp_port=19123,
        )
        self.assertIn("table ip local_vacuum_tap", rules)
        self.assertIn("ether saddr 02:00:00:00:00:03 ip saddr 192.0.2.50", rules)
        self.assertIn("ip daddr != 192.0.2.0/24 tcp dport 1-65535 dnat to 192.0.2.10:19443", rules)
        self.assertNotIn("firewalld", rules)

    def test_pinned_host_matching(self) -> None:
        pinned = {"custom.s3.amazonaws.com"}
        self.assertTrue(is_host_pinned("h2.iot-dns.com", pinned))
        self.assertTrue(is_host_pinned("m1-eu.lifeaiot.com", pinned))
        self.assertTrue(is_host_pinned("custom.s3.amazonaws.com", pinned))
        self.assertFalse(is_host_pinned("tuya-eu-storage.s3.eu-central-1.amazonaws.com", pinned))

    def test_http_extracts_lay_and_rou_payloads(self) -> None:
        lay = _sample_lay_bin()
        rou = _sample_rou_bin()
        req = (
            f"PUT /bucket/123/lay.bin HTTP/1.1\r\nHost: s3.example.com\r\nContent-Length: {len(lay)}\r\n\r\n".encode()
            + lay
            + f"PUT /bucket/123/rou.bin HTTP/1.1\r\nHost: s3.example.com\r\nContent-Length: {len(rou)}\r\n\r\n".encode()
            + rou
        )
        msgs = parse_http_messages(req)
        self.assertEqual(len(msgs), 2)
        extracted = extract_map_payloads_from_http(req)
        self.assertEqual([name for name, _ in extracted], ["live_lay.bin", "live_rou.bin"])
        self.assertEqual(extracted[0][1], lay)
        self.assertEqual(extracted[1][1], rou)

    def test_http_streaming_and_gzip_extraction(self) -> None:
        rou = _sample_rou_bin()
        gz = gzip.compress(rou)
        req1 = f"PUT /p/rou.bin HTTP/1.1\r\nContent-Encoding: gzip\r\nContent-Length: {len(gz)}\r\n\r\n".encode() + gz
        req2_part = b"PUT /p/lay.bin HTTP/1.1\r\nContent-Length: 500\r\n\r\npartial"
        buf = bytearray(req1 + req2_part)
        msgs = consume_http_messages(buf)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(bytes(buf), req2_part)
        extracted = extract_map_payloads_from_http(req1)
        self.assertEqual(extracted, [("live_rou.bin", rou)])

    def test_tls_client_hello_sni_and_ciphers_parser(self) -> None:
        host = b"tuya-eu.s3.amazonaws.com"
        sni_entry = struct.pack("!BH", 0, len(host)) + host
        sni_list = struct.pack("!H", len(sni_entry)) + sni_entry
        ext = struct.pack("!HH", 0, len(sni_list)) + sni_list
        body = (
            b"\x03\x03"
            + b"\x00" * 32
            + b"\x00"
            + struct.pack("!HHH", 4, 0xC027, 0xC02B)
            + b"\x01\x00"
            + struct.pack("!H", len(ext))
            + ext
        )
        hs = b"\x01" + struct.pack("!I", len(body))[1:] + body
        rec = b"\x16\x03\x01" + struct.pack("!H", len(hs)) + hs
        parsed = parse_tls_client_hello(rec)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["sni"], "tuya-eu.s3.amazonaws.com")
        self.assertEqual(parsed["ciphers"], [0xC027, 0xC02B])
        self.assertTrue(parsed["supportsRsa"])
        self.assertTrue(parsed["supportsEcdsa"])

    def test_dns_query_parser(self) -> None:
        pkt = b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\x03www\x06google\x03com\x00\x00\x01\x00\x01"
        name, qtype = parse_dns_query(pkt)
        self.assertEqual(name, "www.google.com")
        self.assertEqual(qtype, 1)

    def test_emudhra_cert_authority_chain_and_tls_handshake(self) -> None:
        ca = CertAuthority()
        try:
            host = "ty-eu-storage-permanent.tuyaeu.com"
            old_certs = x509.load_pem_x509_certificates(ca.build_pem_bundle(host, chain_order="old", key_kind="ec"))
            self.assertEqual(len(old_certs), 4)
            self.assertEqual(old_certs[0].issuer, old_certs[1].subject)
            self.assertIn("AAA Certificate Services", old_certs[1].issuer.rfc4514_string())
            issuer_ski = old_certs[1].extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value.digest
            leaf_aki = old_certs[0].extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value.key_identifier
            self.assertEqual(leaf_aki, issuer_ski)

            new_certs = x509.load_pem_x509_certificates(ca.build_pem_bundle(host, chain_order="new", key_kind="rsa"))
            self.assertEqual(len(new_certs), 4)
            self.assertIn("emSign Root TLS CA - G3", new_certs[1].issuer.rfc4514_string())

            for chain_order, key_kind in (("old", "ec"), ("old", "rsa")):
                ctx = ca.context_for(host, chain_order=chain_order, key_kind=key_kind)
                s1, s2 = socket.socketpair()
                err: list[BaseException] = []

                def server_side() -> None:
                    try:
                        with ctx.wrap_socket(s1, server_side=True) as ss:
                            ss.sendall(b"ok")
                    except BaseException as exc:
                        err.append(exc)
                    finally:
                        s1.close()

                t = threading.Thread(target=server_side)
                t.start()
                cctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                cctx.check_hostname = False
                cctx.verify_mode = ssl.CERT_NONE
                with cctx.wrap_socket(s2, server_hostname=host) as cs:
                    self.assertEqual(cs.recv(2), b"ok")
                s2.close()
                t.join(timeout=3)
                self.assertEqual(err, [])
        finally:
            ca.cleanup()

    def test_tap_state_resets_stale_pinned_hosts_on_ca_mode_upgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "tap_status.json"
            p.write_text(json.dumps({"pinnedHosts": ["ty-eu-storage-permanent.tuyaeu.com"]}))
            st = TapState(p, silly_mac="02:00:00:00:00:03", silly_ip="192.0.2.50", interface="eth0", gateway="192.0.2.1")
            self.assertEqual(st.pinned_hosts, set())
            st.mark_pinned("example.com")
            st.write(active=True)
            st2 = TapState(p, silly_mac="02:00:00:00:00:03", silly_ip="192.0.2.50", interface="eth0", gateway="192.0.2.1")
            self.assertEqual(st2.pinned_hosts, {"example.com"})
            self.assertEqual(json.loads(p.read_text())["caMode"], CA_MODE)


if __name__ == "__main__":
    unittest.main()
