"""Run the DAJ HTTP/1.1 framing library on the Layer 0 frame transport.

The caller owns request routing, ordinary field semantics and connection
policy. Only use trusted outbound header blocks. No sockets or TLS here.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

from domain_library import Catalogue
from layer0_host import MAX_NET_FRAME_BYTES, NetStreamHandle, extract_daj_buf, make_daj_buf
from one_wasm import Image


SOURCE = Path(__file__).with_name("stdlib") / "http1_net.daj"
COMPLETE = 90
ERRORS = {91: "invalid_framing", 92: "length_overflow", 93: "premature_eof"}


class HttpError(ValueError):
    """Framing or transport failure. Never automatically retry a send."""


@dataclass(frozen=True)
class HttpPart:
    """Bytes consumed from this input and their decoded contributions."""

    consumed: int
    head: bytes
    body: bytes


@dataclass(frozen=True)
class HttpMessage:
    head: bytes
    body: bytes
    status: int  # Zero for requests.


def _frames(data: bytes) -> Iterator[bytes]:
    for start in range(0, len(data), MAX_NET_FRAME_BYTES):
        yield data[start:start + MAX_NET_FRAME_BYTES]


class HttpCodec:
    """Verify and compile once, then share the stateless images across streams."""

    def __init__(self, *, cache_dir: Path | None = None):
        self.library = Catalogue.load(SOURCE, cache_dir=cache_dir)
        self.start = Image(self.library, "http_start")
        self.read_frame = Image(self.library, "http_read_frame")
        self.eof = Image(self.library, "http_eof")
        self.finish_head = Image(self.library, "http_finish_head")
        self.number = Image(self.library, "http_number")
        self.crlf = Image(self.library, "http_crlf")

    def decoder(self, *, response: bool, head_only: bool = False) -> HttpDecoder:
        """For replies to HEAD set both flags. Start a fresh decoder per message."""
        return HttpDecoder(self, response, head_only)

    def encode(self, head: bytes, body: bytes | Iterable[bytes], *, response: bool,
               head_only: bool = False) -> Iterator[bytes]:
        """Supply the start line and fields ending in CRLF, without a blank line.

        Pass bytes for fixed length, an iterable of byte chunks for chunked.
        The first yield follows validation of the entire unframed head.
        """
        if not isinstance(head, bytes):
            raise TypeError("expected header bytes")
        decoder = self.decoder(response=response, head_only=head_only)
        decoder.push(head)
        if decoder.headers_complete:
            raise HttpError("unexpected_end_of_headers")
        chunked = not isinstance(body, bytes)
        suffix = self.finish_head.run(dict(s=decoder.state, chunked=chunked, length=0 if chunked else len(body)))
        if not suffix["used"]:
            raise HttpError("invalid_outbound_head")
        yield head
        yield extract_daj_buf(suffix, 40)
        if not chunked:
            yield body
            return
        terminator = extract_daj_buf(self.crlf.run({}), 40)
        for chunk in body:
            if not isinstance(chunk, bytes):
                raise TypeError("expected byte chunks")
            if chunk:
                yield extract_daj_buf(self.number.run(dict(value=len(chunk), chunk=True)), 40)
                yield chunk
                yield terminator
        yield extract_daj_buf(self.number.run(dict(value=0, chunk=True)), 40)


class HttpDecoder:
    """Incremental decoder. Retain any suffix after part.consumed for the next message."""

    def __init__(self, codec: HttpCodec, response: bool, head_only: bool):
        self.codec = codec
        self.state = codec.start.run(dict(response=response, head_only=head_only))
        self.headers_complete = False

    @property
    def complete(self) -> bool:
        return self.state["phase"] == COMPLETE

    @property
    def status(self) -> int:
        return self.state["status"]

    def _check(self) -> None:
        phase = self.state["phase"]
        if phase in ERRORS:
            raise HttpError(ERRORS[phase])

    def push(self, data: bytes) -> HttpPart:
        self._check()
        head = bytearray()
        body = bytearray()
        consumed = 0
        for frame in _frames(data):
            buf = make_daj_buf(frame, MAX_NET_FRAME_BYTES)
            start = 0
            while start < len(frame) and not self.complete:
                part = self.codec.read_frame.run(dict(s=self.state, start=start, frame=buf))
                self.state = part["state"]
                self._check()
                end = part["next_pos"]
                if not self.headers_complete:
                    head.extend(frame[start:end])
                    self.headers_complete = part["headers"]
                elif part["payload"]:
                    body.extend(frame[start:end])
                consumed += end - start
                start = end
            if self.complete:
                break
        return HttpPart(consumed, bytes(head), bytes(body))

    def finish(self) -> None:
        """Signal an orderly EOF. Discard provisional output on any failure."""
        self.state = self.codec.eof.run({"s": self.state})
        self._check()


class HttpStream:
    """One granted NetStream. The convenience receive buffers one message.

    An empty frame signals orderly EOF by agreement with the local peer.
    Call receive only for expected messages, including informational replies.
    Drop this stream after an error, EOF or protocol switch.
    """

    def __init__(self, codec: HttpCodec, net: NetStreamHandle):
        self.codec = codec
        self.net = net
        self._pending = b""
        self._closed = False

    def send(self, head: bytes, body: bytes | Iterable[bytes] = b"", *,
             response: bool, head_only: bool = False) -> None:
        if self._closed:
            raise HttpError("stream_closed")
        # Stay closed if an exception interrupts a partially transmitted message.
        self._closed = True
        for piece in self.codec.encode(head, body, response=response, head_only=head_only):
            for frame in _frames(piece):
                result = self.net.send_frame(make_daj_buf(frame, MAX_NET_FRAME_BYTES))
                if "err" in result:
                    raise HttpError(result["err"])
        self._closed = False

    def receive(self, *, response: bool, head_only: bool = False) -> HttpMessage:
        if self._closed:
            raise HttpError("stream_closed")
        self._closed = True
        decoder = self.codec.decoder(response=response, head_only=head_only)
        head = bytearray()
        body = bytearray()
        eof = False
        while not decoder.complete:
            # Even buffered data must respect subsequent capability revocation.
            capacity = min(self.net.quota_left, MAX_NET_FRAME_BYTES)
            if not self._pending:
                result = self.net.recv_frame(capacity)
                if "err" in result:
                    raise HttpError(result["err"])
                self._pending = extract_daj_buf(result["ok"], MAX_NET_FRAME_BYTES)
                if not self._pending:
                    decoder.finish()
                    eof = True
                    break
            part = decoder.push(self._pending)
            head.extend(part.head)
            body.extend(part.body)
            self._pending = self._pending[part.consumed:]
        self._closed = eof or decoder.status == 101
        return HttpMessage(bytes(head), bytes(body), decoder.status)
