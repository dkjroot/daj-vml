"""HTTP/1.1 framing over the verified DAJ library, without opening a socket."""

from pathlib import Path
import random
import unittest

from canonical_wasm import compile_canonical_wasm_from_file
from domain_library import Catalogue
from fmt import format_source
from http1_stream import HttpCodec, HttpError, HttpMessage, HttpStream, SOURCE
from layer0_host import Layer0Host, Layer0SecurityError, MAX_NET_FRAME_BYTES, make_daj_buf
from one_wasm import Image
from tree import Diagnostic


REQUEST = b"POST /upload?x=1 HTTP/1.1\r\nHost: example.test:8080\r\n"
RESPONSE = b"HTTP/1.1 200 OK\r\n"
FIXED = REQUEST + b"Content-Length: 5\r\n\r\n"
CHUNKED = RESPONSE + b"Transfer-Encoding: chunked\r\n\r\n"
BODY = b"\0a\xff\r\n"
CHUNKS = b'2 ; a = "b;\\\"c";flag\r\n\0a\r\n03;x=y\r\n\xff\r\n\r\n0;last\r\nX-Note: ok\r\n\r\n'
DEMO = Path(__file__).parent / "examples" / "tools" / "http_body.daj"


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.codec = HttpCodec()
        cls.granted = Catalogue.from_module(
            'grant net.https "https://example.test"\n'
            'fn ready() -> r: bool\n  post r\n{\n  true\n}\n'
        )

    def test_canonical_sources_and_mutated_proofs(self):
        for path in (SOURCE, SOURCE.with_name("http1_write.daj"), SOURCE.with_name("http1.daj"), DEMO):
            text = path.read_text(encoding="utf-8")
            self.assertEqual(format_source(text), text)
        source = SOURCE.with_name("http1.daj").read_text(encoding="utf-8")
        for old, new in (
            ("s.remaining - available", "s.remaining"),
            ("if s.framing != 0 or s.trailer", "if s.trailer"),
            ("s.phase == 25 { return {s with phase: 90}", "s.phase == 17 { return {s with phase: 90}"),
        ):
            self.assertIn(old, source)
            with self.subTest(old=old), self.assertRaises(Diagnostic) as error:
                Catalogue.from_module(source.replace(old, new))
            self.assertEqual(error.exception.code, "POSTCONDITION")

    def test_every_split_and_byte_at_a_time(self):
        for response, head, payload in ((False, FIXED, BODY), (True, CHUNKED, CHUNKS)):
            wire = head + payload
            fragments = [[wire[:i], wire[i:]] for i in range(len(wire) + 1)]
            fragments.append([bytes([b]) for b in wire])
            for parts in fragments:
                decoder = self.codec.decoder(response=response)
                seen = [decoder.push(piece) for piece in parts]
                self.assertTrue(decoder.complete)
                self.assertEqual(sum(p.consumed for p in seen), len(wire))
                self.assertEqual(b"".join(p.head for p in seen), head)
                self.assertEqual(b"".join(p.body for p in seen), BODY)
                self.assertEqual(decoder.push(b"extra").consumed, 0)
                decoder.finish()

    def test_all_proper_prefixes_truncate_and_remain_failed(self):
        for response, wire in ((False, FIXED + BODY), (True, CHUNKED + CHUNKS)):
            for end in range(len(wire)):
                decoder = self.codec.decoder(response=response)
                decoder.push(wire[:end])
                with self.assertRaisesRegex(HttpError, "premature_eof"):
                    decoder.finish()
                with self.assertRaisesRegex(HttpError, "premature_eof"):
                    decoder.push(wire[end:])

    def test_start_lines_and_field_syntax(self):
        for wire in (
            b"GET / HTTP/1.0\r\nHost: x\r\n\r\n", b"GET / HTTP/1.1\r\n\r\n",
            b"GET / HTTP/1.1\nHost: x\n\n", b"G@T / HTTP/1.1\r\nHost: x\r\n\r\n",
            b"GET  / HTTP/1.1\r\nHost: x\r\n\r\n", b"GET /# HTTP/1.1\r\nHost: x\r\n\r\n",
            b"GET / HTTP/1.1\r\nHost: \t\r\n\r\n", b"GET / HTTP/1.1\r\nHost: a:65536\r\n\r\n",
            b"GET / HTTP/1.1\r\nHost: a b\r\n\r\n", b"GET / HTTP/1.1\r\nHost: a:\r\n\r\n",
            b"HTTP/1.1 099 Bad\r\n\r\n", b"HTTP/1.1 600 Bad\r\n\r\n",
            b"HTTP/1.1 200\r\n\r\n", b"HTTP/1.1 200 \0\r\n\r\n",
        ):
            self.invalid(wire, response=wire.startswith(b"HTTP/"))
        for fields in (
            b"Host: x", b" hoSt: y", b"X: a\r\n\tb", b"X: a\0", b"X:\x7f",
            b"X : a", b": none", b"X: a\rb", b"Content-Length : 3",
            b"Content-Length: 0\r\ncOnTeNt-LeNgTh: 0", b"Content-Length: +1",
            b"Content-Length: -1", b"Content-Length:", b"Content-Length: 1, 1",
            b"Content-Length: 1 2", b"Transfer-Encoding: gzip",
            b"Transfer-Encoding: chunked, chunked", b"Transfer-Encoding: chunkedX",
            b"Transfer-Encoding: chunke", b"Transfer-Encoding: chunked;ext=1",
            b"Transfer-Encoding: chunked\r\nTransfer-Encoding: chunked",
            b"Transfer-Encoding: chunked\r\ncontent-length: 1",
            b"Content-Length: 0\r\nTransfer-Encoding: Chunked",
        ):
            self.invalid(REQUEST + fields + b"\r\n\r\n")
        good = (REQUEST + b"Hostess: \r\nTransfer-Encoding-X: 2\r\nContent-Lengt: a\r\n"
                b"X: \xff\r\ncONtent-LENGTH:\t00005 \t\r\n\r\n")
        result = self.codec.decoder(response=False).push(good + BODY + b"next")
        self.assertEqual((result.head, result.body, result.consumed), (good, BODY, len(good) + 5))

    def invalid(self, wire, *, response=False, reason="invalid_framing"):
        decoder = self.codec.decoder(response=response)
        with self.subTest(wire=wire), self.assertRaisesRegex(HttpError, reason):
            decoder.push(wire)
        with self.assertRaisesRegex(HttpError, reason):
            decoder.push(REQUEST)

    def test_chunk_boundaries_extensions_and_trailers(self):
        for payload in (
            b"\r\n", b"Z\r\n", b"+1\r\n", b"1\n", b"1\r\nX\n", b"1\r\nX\r!",
            b"1;\r\n", b"1;n=\r\n", b'1;n="unterminated\r\n', b'1;n="a"x\r\n',
            b"0\r\n Content: a\r\n\r\n", b"0\r\nHost: example\r\n\r\n",
            b"0\r\nContent-length: 7\r\n\r\n", b"0\r\nTransfer-Encoding: chunked\r\n\r\n",
        ):
            self.invalid(CHUNKED + payload, response=True)
        decoder = self.codec.decoder(response=True)
        head = RESPONSE + b"Transfer-Encoding: \tcHuNkEd\t\r\n\r\n"
        part = decoder.push(head + b'A;name=""\r\n0123456789\r\n00\r\n\r\nextra')
        self.assertTrue(decoder.complete)
        self.assertEqual(part.body, b"0123456789")

    def test_no_body_and_eof_rules(self):
        for head, is_head in (
            (b"HTTP/1.1 100 Continue\r\n", False),
            (b"HTTP/1.1 204 No Content\r\n", False),
            (b"HTTP/1.1 304 Not Modified\r\nContent-Length: 123\r\n", False),
            (RESPONSE + b"Content-Length: 123\r\n", True),
            (RESPONSE + b"Transfer-Encoding: chunked\r\n", True),
        ):
            decoder = self.codec.decoder(response=True, head_only=is_head)
            part = decoder.push(head + b"\r\nmore")
            self.assertTrue(decoder.complete)
            self.assertEqual((part.consumed, part.body), (len(head) + 2, b""))
        self.invalid(b"HTTP/1.1 204 Empty\r\nContent-Length: 0\r\n\r\n", response=True)
        self.invalid(b"HTTP/1.1 101 Switch\r\nTransfer-Encoding: chunked\r\n\r\n", response=True)
        decoder = self.codec.decoder(response=True)
        self.assertEqual(decoder.push(RESPONSE + b"\r\nhello").body, b"hello")
        self.assertFalse(decoder.complete)
        self.assertEqual(decoder.push(b"\x00").body, b"\x00")
        decoder.finish()
        self.assertTrue(decoder.complete)
        decoder = self.codec.decoder(response=False)
        self.assertEqual(decoder.push(REQUEST + b"\r\nnext").consumed, len(REQUEST) + 2)
        self.assertTrue(decoder.complete)

    def test_u64_limits_without_allocating_the_declared_length(self):
        self.invalid(REQUEST + b"Content-Length: 18446744073709551616\r\n\r\n", reason="length_overflow")
        self.invalid(CHUNKED + b"10000000000000000\r\n", response=True, reason="length_overflow")
        for response, wire in (
            (False, REQUEST + b"Content-Length: 18446744073709551615\r\n\r\n"),
            (True, CHUNKED + b"FFFFffffFFFFffff\r\n"),
        ):
            decoder = self.codec.decoder(response=response)
            self.assertEqual(decoder.push(wire + b"a").body, b"a")
            self.assertEqual(decoder.state["remaining"], 2**64 - 2)
            with self.assertRaisesRegex(HttpError, "premature_eof"):
                decoder.finish()

    def test_core_vir_wasm_and_canonical_wasm_agree(self):
        cat = self.codec.library
        pure = SOURCE.with_name("http1_write.daj")
        canonical = compile_canonical_wasm_from_file(pure, "http_feed", catalogue=cat)
        vir = Image(cat, "http_feed")
        for response, wire in ((False, FIXED + BODY), (True, CHUNKED + CHUNKS),
                               (False, REQUEST + b"Content-Length: 1\r\nContent-Length: 2\r\n\r\n")):
            s = cat.run("http_start", dict(response=response, head_only=False))
            pos = 0
            while pos < len(wire) and s["phase"] < 90:
                args = dict(s=s, start=pos, **make_daj_buf(wire, MAX_NET_FRAME_BYTES))
                expected = cat.run("http_feed", args)
                self.assertEqual(vir.run(args), expected)
                self.assertEqual(canonical.run(args), expected)
                self.assertGreater(expected["next_pos"], pos)
                pos, s = expected["next_pos"], expected["state"]
        number = compile_canonical_wasm_from_file(pure, "http_number", catalogue=cat)
        for value in (0, 1, 10, 15, 16, 256, 2**32, 2**63, 2**64-1):
            for chunk in (True, False):
                args = dict(value=value, chunk=chunk)
                result = self.codec.number.run(args)
                self.assertEqual(result, cat.run("http_number", args))
                self.assertEqual(result, number.run(args))
                wire = bytes(result["data"][:result["used"]])
                if chunk:
                    self.assertEqual(wire, f"{value:x}\r\n".encode() if value else b"0\r\n\r\n")
                else:
                    self.assertEqual(wire, f"Content-Length: {value}\r\n\r\n".encode())

    def test_generated_frames_round_trip_with_random_fragmentation(self):
        rng = random.Random(74)
        for i in range(40):
            response = i % 2 == 1
            head = RESPONSE if response else REQUEST
            chunks = [rng.randbytes(rng.randrange(100)) for _ in range(i % 7)]
            body = b"".join(chunks)
            chunked = i % 4 > 1
            wire = b"".join(self.codec.encode(head, iter(chunks) if chunked else body, response=response))
            if chunked:
                framed = b"".join(f"{len(c):x}\r\n".encode() + c + b"\r\n" for c in chunks if c)
                expected = head + b"Transfer-Encoding: chunked\r\n\r\n" + framed + b"0\r\n\r\n"
            else:
                expected = head + f"Content-Length: {len(body)}\r\n\r\n".encode() + body
            self.assertEqual(wire, expected)
            decoder = self.codec.decoder(response=response)
            seen = bytearray()
            while wire:
                cut = rng.randint(1, 51)
                seen.extend(decoder.push(wire[:cut]).body)
                wire = wire[cut:]
            self.assertTrue(decoder.complete)
            self.assertEqual(seen, body)

    def test_writes_validate_before_transmission(self):
        for head, body in (
            (b"GET / HTTP/1.1\r\n", b""),
            (REQUEST + b"\r\n", b"x"),
            (REQUEST + b"\r\n" + REQUEST, b""),
            (REQUEST + b"Content-Length: 42\r\n", b"x"),
            (REQUEST + b"Transfer-Encoding: chunked\r\n", [b"x"]),
            (REQUEST + b"Unfinished", b""),
            (b"HTTP/1.1 204 No Content\r\n", b"x"),
            (b"HTTP/1.1 304 Not Modified\r\n", [b"x"]),
        ):
            net = Layer0Host.open_net_stream(self.granted)
            stream = HttpStream(self.codec, net)
            with self.subTest(head=head), self.assertRaises(HttpError):
                stream.send(head, body, response=head.startswith(b"HTTP/"))
            self.assertEqual(net.tx_history, [])
        self.assertEqual(b"".join(self.codec.encode(RESPONSE, b"", response=True, head_only=True)),
                         RESPONSE + b"\r\n")

    def test_large_fields_and_body_across_transport_frames(self):
        head = REQUEST + b"X-Long: " + b"z" * 8192 + b"\r\n"
        payload = bytes(range(256)) * 1024
        for body in (payload, (b"", payload[:17], payload[17:])):
            # The loopback peer echoes each transport frame unchanged.
            net = Layer0Host.open_net_stream(self.granted, responder=lambda data: data, byte_quota=600_000)
            stream = HttpStream(self.codec, net)
            stream.send(head, body, response=False)
            message = stream.receive(response=False)
            self.assertTrue(message.head.startswith(head))
            self.assertEqual(message.body, payload)
            self.assertEqual(message.status, 0)
            self.assertTrue(all(0 < len(f) <= MAX_NET_FRAME_BYTES for f in net.tx_history))
            self.assertEqual(net.quota_left, 600_000 - 2 * sum(map(len, net.tx_history)))

    def test_layer_zero_send_model_and_data_preservation(self):
        cat = self.codec.library
        piece = self.codec.number.run(dict(value=2**64 - 1, chunk=False))
        packet = Image(cat, "http_piece_frame").run({"piece": piece})
        self.assertEqual(packet, cat.run("http_piece_frame", {"piece": piece}))
        self.assertEqual(packet["data"][:packet["used"]], piece["data"])
        for fault, error in ((0, None), (1, "timeout"), (2, "outcome_unknown")):
            chan = dict(connected=True, fault_code=fault, tx_frames=0, rx_frames=0, quota_left=100, last_len=0)
            result = cat.run("http_send_piece", {"net": {"chan": [chan]}, "piece": piece})
            self.assertEqual(result["result"], {"err": error} if error else {"ok": 40})
            if not error:
                self.assertEqual(result["state"]["net"]["chan"][0]["quota_left"], 60)

    def test_multiple_replies_and_partial_transport(self):
        interim = b"HTTP/1.1 100 Continue\r\n\r\n"
        following = b"HTTP/1.1 204 No Content\r\n\r\n"
        replies = (interim + CHUNKED[:5], CHUNKED[5:] + CHUNKS + following)
        def peer(frame):
            return replies if frame == BODY else ()
        net = Layer0Host.open_net_stream(self.granted, responder=peer,
                                         byte_quota=len(FIXED + BODY) + sum(map(len, replies)))
        stream = HttpStream(self.codec, net)
        stream.send(REQUEST, BODY, response=False)
        self.assertEqual(b"".join(net.tx_history), FIXED + BODY)
        self.assertEqual(stream.receive(response=True), HttpMessage(interim, b"", 100))
        self.assertEqual(stream.receive(response=True), HttpMessage(CHUNKED, BODY, 200))
        self.assertEqual(net.quota_left, 0)
        self.assertEqual(stream.receive(response=True), HttpMessage(following, b"", 204))

    def test_transport_eof_timeout_grants_revocation_and_ambiguous_send(self):
        with self.assertRaises(Layer0SecurityError):
            Layer0Host.open_net_stream(self.codec.library)
        for fault in ("timeout", "disconnected", "outcome_unknown", "quota_exceeded"):
            net = Layer0Host.open_net_stream(
                self.granted, connected=fault != "disconnected", byte_quota=1 if fault == "quota_exceeded" else 4096,
                fault_mode=fault if fault in ("timeout", "outcome_unknown") else "none")
            stream = HttpStream(self.codec, net)
            with self.assertRaisesRegex(HttpError, fault):
                stream.send(REQUEST, BODY, response=False)
            with self.assertRaisesRegex(HttpError, "stream_closed"):
                stream.send(REQUEST, BODY, response=False)
            self.assertEqual(len(net.tx_history), int(fault == "outcome_unknown"))

        for frames, error in (
            ((RESPONSE + b"\r\nabc", b""), None),
            ((RESPONSE + b"\r\nabc",), "timeout"),
            ((CHUNKED + b"3\r\nabc", b""), "premature_eof"),
            ((RESPONSE + b"Content-Length: 4\r\n\r\nabc", b""), "premature_eof"),
        ):
            net = Layer0Host.open_net_stream(self.granted, responder=lambda _: frames)
            net.send_frame(make_daj_buf(b"probe", MAX_NET_FRAME_BYTES))
            stream = HttpStream(self.codec, net)
            if error:
                with self.assertRaisesRegex(HttpError, error):
                    stream.receive(response=True)
            else:
                self.assertEqual(stream.receive(response=True).body, b"abc")
            with self.assertRaisesRegex(HttpError, "stream_closed"):
                stream.receive(response=True)

        net = Layer0Host.open_net_stream(self.granted, responder=lambda _: (FIXED + BODY) * 2)
        net.send_frame(make_daj_buf(b"probe", MAX_NET_FRAME_BYTES))
        stream = HttpStream(self.codec, net)
        self.assertEqual(stream.receive(response=False).body, BODY)
        net.revoke()
        with self.assertRaisesRegex(Layer0SecurityError, "revoked"):
            stream.receive(response=False)

    def test_capture_only_emits_whole_valid_request_bodies(self):
        cat = Catalogue.load(DEMO)
        image = Image(cat, "request_body")
        chunked = REQUEST + b"Transfer-Encoding: chunked\r\n\r\n" + CHUNKS
        for wire, expected in ((FIXED + BODY, b"+" + BODY), (chunked, b"+" + BODY),
                               (REQUEST + b"\r\n", b"+"), (chunked[:-1], b"!"),
                               (FIXED + BODY + b"extra", b"!"), (b"", b"!")):
            args = {"b": make_daj_buf(wire, MAX_NET_FRAME_BYTES)}
            out = image.run(args)
            self.assertEqual(bytes(out["data"][:out["used"]]), expected)
            self.assertEqual(out, cat.run("request_body", args))


if __name__ == "__main__":
    unittest.main()
