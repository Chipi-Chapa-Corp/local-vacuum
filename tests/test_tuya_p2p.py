import os
import struct
import unittest

from app.tuya_p2p import (
    ALBUM_HIGH_CMD,
    ALBUM_LOW_DOWNLOAD,
    ALBUM_LOW_QUERY,
    AlbumStreamParser,
    KCP_CMD_PUSH,
    KcpConvState,
    STUN_BINDING_REQUEST,
    STUN_BINDING_RESPONSE,
    build_cancel_download_command,
    build_imm_login,
    build_query_album_command,
    build_start_download_command,
    build_stun_binding_request,
    build_stun_binding_response,
    encode_kcp_segment,
    is_stun_packet,
    parse_host_candidate,
    parse_kcp_datagram,
    parse_sdp_answer,
    seal_imm,
    unseal_imm,
)


def _album_chunk(name: bytes, pkt_idx: int, total_size: int, chunk: bytes) -> bytes:
    return (
        struct.pack("<IIIII", 1, 1000, 5, pkt_idx, 2)
        + name.ljust(48, b"\x00")
        + struct.pack("<III", len(chunk), total_size, 0)
        + chunk
    )


class TuyaP2pTests(unittest.TestCase):
    def test_stun_request_and_response_format(self) -> None:
        txid = os.urandom(12)
        req = build_stun_binding_request(txid, "locU", "remU", "remSecretPwd", tiebreaker=b"\x01" * 8)
        self.assertTrue(is_stun_packet(req))
        self.assertEqual(struct.unpack_from(">H", req, 0)[0], STUN_BINDING_REQUEST)
        self.assertEqual(req[8:20], txid)

        resp = build_stun_binding_response(txid, ("192.168.0.251", 42000), "locSecretPwd")
        self.assertTrue(is_stun_packet(resp))
        self.assertEqual(struct.unpack_from(">H", resp, 0)[0], STUN_BINDING_RESPONSE)
        self.assertEqual(resp[8:20], txid)

    def test_sdp_answer_and_candidate_parsers(self) -> None:
        sdp = (
            "v=0\r\n"
            "a=ice-ufrag:P2h9\r\n"
            "a=ice-pwd:sxOl6oPdMCqBQ6baYuxEfAES\r\n"
            "a=aes-key:66306131393330613038353336346232\r\n"
        )
        ufrag, pwd, key = parse_sdp_answer(sdp)
        self.assertEqual(ufrag, "P2h9")
        self.assertEqual(pwd, "sxOl6oPdMCqBQ6baYuxEfAES")
        self.assertEqual(key, b"f0a1930a085364b2")

        self.assertEqual(
            parse_host_candidate("a=candidate:298 1 UDP 2130706431 192.168.0.251 52063 typ host\r\n"),
            ("192.168.0.251", 52063),
        )
        self.assertIsNone(parse_host_candidate("a=candidate:192 1 UDP 16777215 57.131.132.123 59580 typ relay\r\n"))

    def test_imm_seal_unseal_and_kcp_roundtrip(self) -> None:
        key = b"0123456789abcdef"
        login = build_imm_login("ad22aba3", "localkey12345678")
        self.assertEqual(len(login), 104)
        sealed = seal_imm(key, login)
        self.assertEqual(unseal_imm(key, sealed), login)

        pkt = encode_kcp_segment(key, 5, KCP_CMD_PUSH, sn=0, una=0, ts=1234, payload=sealed, frg=0)
        parsed = parse_kcp_datagram(key, pkt)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0][0], 5)
        self.assertEqual(parsed[0][7], sealed)
        self.assertEqual(parse_kcp_datagram(b"wrongkeywrongkey", pkt), [])

    def test_kcp_conv_state_reorders_out_of_order_and_multi_fragment_messages(self) -> None:
        conv = KcpConvState()
        self.assertEqual(conv.push(1, 0, b"world"), [])
        self.assertEqual(conv.recv_una, 0)
        msgs = conv.push(0, 1, b"hello ")
        self.assertEqual(msgs, [b"hello world"])
        self.assertEqual(conv.recv_una, 2)
        self.assertEqual(conv.push(0, 1, b"dup"), [])

    def test_album_command_builders(self) -> None:
        q = build_query_album_command(3)
        self.assertEqual(struct.unpack_from("<IIIHHI", q, 0), (0x12345678, 3, 0, ALBUM_HIGH_CMD, ALBUM_LOW_QUERY, 116))
        self.assertTrue(q[24:].startswith(b"ipc_sweeper_robot\x00"))

        dl = build_start_download_command(4, (b"map.bin.stream", b"cleanPath.bin.stream"))
        self.assertEqual(struct.unpack_from("<IIIHHI", dl, 0), (0x12345678, 4, 0, ALBUM_HIGH_CMD, ALBUM_LOW_DOWNLOAD, 160))
        self.assertEqual(struct.unpack_from("<II", dl, 20), (0, 0))
        self.assertEqual(struct.unpack_from("<II", dl, 76), (0, 2))

        cancel = build_cancel_download_command(5)
        self.assertEqual(struct.unpack_from("<IIIHHI", cancel, 0), (0x12345678, 5, 0, ALBUM_HIGH_CMD, ALBUM_LOW_DOWNLOAD, 72))
        self.assertEqual(struct.unpack_from("<II", cancel, 20), (0, 4))

    def test_album_stream_parser_reassembles_split_and_multiple_files(self) -> None:
        parser = AlbumStreamParser()
        map_blob = bytes(range(256)) * 6
        path_blob = b"\xaa\xbb\xcc\xdd" * 400
        wire = (
            _album_chunk(b"map.bin.stream", 0, len(map_blob), map_blob[:1200])
            + _album_chunk(b"map.bin.stream", 1, len(map_blob), map_blob[1200:])
            + _album_chunk(b"cleanPath.bin.stream", 2, len(path_blob), path_blob[:1200])
            + _album_chunk(b"cleanPath.bin.stream", 3, len(path_blob), path_blob[1200:])
        )
        out = []
        for i in range(0, len(wire), 137):
            out.extend(parser.feed(wire[i : i + 137]))
        self.assertEqual(out, [("map.bin.stream", map_blob), ("cleanPath.bin.stream", path_blob)])


if __name__ == "__main__":
    unittest.main()
