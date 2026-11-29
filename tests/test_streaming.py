"""آزمون انتقال body بدون اتصال شبکه."""

import io
import unittest

from local_proxy.headers import BodyFraming
from local_proxy.models import LimitsConfig
from local_proxy.streaming import BodyFramingError, stream_body


class RecordingReader(io.BytesIO):
    def __init__(self, data, events, max_read=None):
        super().__init__(data)
        self.events = events
        self.max_read = max_read

    def read(self, size=-1):
        self.events.append(("read", size))
        return super().read(min(size, self.max_read) if self.max_read else size)

    def readline(self, size=-1):
        self.events.append(("readline", size))
        return super().readline(size)


class RecordingWriter(io.BytesIO):
    def __init__(self, events, max_write=None):
        super().__init__()
        self.events = events
        self.max_write = max_write

    def write(self, data):
        self.events.append(("write", bytes(data)))
        return super().write(data[:self.max_write] if self.max_write else data)


class StreamingTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.limits = LimitsConfig(128, 100, 3)

    def transfer(self, data, kind, length=None, reader_limit=None, writer_limit=None):
        reader = RecordingReader(data, self.events, reader_limit)
        writer = RecordingWriter(self.events, writer_limit)
        result = stream_body(reader, writer, BodyFraming(kind, length, False), self.limits)
        return result, reader, writer

    def test_content_length_zero_and_remaining_bytes(self):
        result, reader, writer = self.transfer(b"abcNEXT", "content_length", 0)
        self.assertEqual((result, writer.getvalue(), self.events), (0, b"", []))
        self.assertEqual(reader.read(), b"abcNEXT")

    def test_content_length_short_reads_and_extra_bytes(self):
        result, reader, writer = self.transfer(b"abcdefNEXT", "content_length", 6, 2)
        self.assertEqual(result, 6)
        self.assertEqual(writer.getvalue(), b"abcdef")
        self.assertEqual(reader.read(), b"NEXT")
        self.assertTrue(all(size <= 3 for action, size in self.events if action == "read" and size >= 0))

    def test_content_length_early_eof(self):
        with self.assertRaises(BodyFramingError):
            self.transfer(b"abc", "content_length", 4)

    def test_partial_writes_and_backpressure(self):
        result, _, writer = self.transfer(b"abcdef", "content_length", 6, writer_limit=2)
        self.assertEqual((result, writer.getvalue()), (6, b"abcdef"))
        self.assertEqual(self.events, [("read", 3), ("write", b"abc"), ("write", b"c"),
                                       ("read", 3), ("write", b"def"), ("write", b"f")])

    def test_invalid_writer_counts(self):
        for count in (None, 0, -1, 4, True, 1.5):
            class BadWriter:
                def write(self, data):
                    return count
            with self.subTest(count=count), self.assertRaises(OSError):
                stream_body(io.BytesIO(b"abc"), BadWriter(), BodyFraming("content_length", 3, False), self.limits)

    def test_chunked_multiple_and_extra_bytes(self):
        result, reader, writer = self.transfer(b"4\r\nWiki\r\n5\r\npedia\r\n0\r\n\r\nNEXT", "chunked")
        self.assertEqual(result, 9)
        self.assertEqual(writer.getvalue(), b"3\r\nWik\r\n1\r\ni\r\n3\r\nped\r\n2\r\nia\r\n0\r\n\r\n")
        self.assertEqual(reader.read(), b"NEXT")

    def test_chunked_empty_and_short_reads(self):
        result, _, writer = self.transfer(b"0\r\n\r\nNEXT", "chunked", reader_limit=1)
        self.assertEqual((result, writer.getvalue()), (0, b"0\r\n\r\n"))
        self.events.clear()
        result, _, writer = self.transfer(b"3\r\nabc\r\n0\r\n\r\n", "chunked", reader_limit=1)
        self.assertEqual((result, writer.getvalue()), (3, b"1\r\na\r\n1\r\nb\r\n1\r\nc\r\n0\r\n\r\n"))

    def test_chunked_buffer_and_order(self):
        payload = b"x" * 1000
        result, _, writer = self.transfer(b"3e8\r\n" + payload + b"\r\n0\r\n\r\n", "chunked")
        self.assertEqual(result, len(payload))
        self.assertTrue(writer.getvalue().endswith(b"0\r\n\r\n"))
        body_reads = [size for action, size in self.events if action == "read"]
        self.assertTrue(all(size <= 3 for size in body_reads))
        self.assertTrue(all(len(data) <= 3 for action, data in self.events if action == "write" and data == b"xxx"))
        self.assertEqual(self.events[1:5], [("read", 3), ("write", b"3\r\n"),
                                           ("write", b"xxx"), ("write", b"\r\n")])

    def test_chunk_sizes_and_limit(self):
        for size in (b"a", b"A", b"000A"):
            with self.subTest(size=size):
                self.events.clear()
                result, _, _ = self.transfer(size + b"\r\n" + b"x" * 10 + b"\r\n0\r\n\r\n", "chunked")
                self.assertEqual(result, 10)
        for size in (b"00000000000000001", b"FFFFFFFFFFFFFFFF"):
            with self.subTest(size=size):
                reader, writer = io.BytesIO(size + b"\r\n"), io.BytesIO()
                with self.assertRaises(BodyFramingError) as caught:
                    stream_body(reader, writer, BodyFraming("chunked", None, False), self.limits)
                self.assertIn("EOF", str(caught.exception))
        reader = io.BytesIO(b"10000000000000000\r\n")
        with self.assertRaisesRegex(BodyFramingError, "size exceeds"):
            stream_body(reader, io.BytesIO(), BodyFraming("chunked", None, False), self.limits)

    def test_valid_chunk_extensions(self):
        for extension in (b";foo", b"; foo = bar;baz=qux", b';x="quoted value"',
                          b';x="a\\\"b\\\\c"', b';x="\xff"', b';x=""'):
            with self.subTest(extension=extension):
                self.events.clear()
                result, _, writer = self.transfer(b"1" + extension + b"\r\na\r\n0\r\n\r\n", "chunked")
                self.assertEqual((result, writer.getvalue()), (1, b"1\r\na\r\n0\r\n\r\n"))

    def test_invalid_chunk_input_never_writes_terminal(self):
        cases = (b"", b"1", b"g\r\n", b"+1\r\n", b"1;\r\n", b"1;=x\r\n",
                 b"1;x=\r\n", b'1;x="unterminated\r\n', b'1;x="bad\x00"\r\n',
                 b"1\n", b"1\r\n", b"1\r\na", b"1\r\naX\n", b"0\r\n",
                 b"0\r\n\r", b"0\r\nTrailer: value\r\n\r\n", b"1\r\na\r\n0\r\nX: x\r\n\r\n")
        for data in cases:
            with self.subTest(data=data):
                writer = io.BytesIO()
                with self.assertRaises(BodyFramingError):
                    stream_body(io.BytesIO(data), writer, BodyFraming("chunked", None, False), self.limits)
                self.assertFalse(writer.getvalue().endswith(b"0\r\n\r\n"))

    def test_chunk_metadata_limit(self):
        limits = LimitsConfig(5, 100, 3)
        result = stream_body(io.BytesIO(b"001\r\na\r\n0\r\n\r\n"), io.BytesIO(),
                             BodyFraming("chunked", None, False), limits)
        self.assertEqual(result, 1)
        with self.assertRaises(BodyFramingError):
            stream_body(io.BytesIO(b"0001\r\na\r\n0\r\n\r\n"), io.BytesIO(),
                        BodyFraming("chunked", None, False), limits)

    def test_none_has_no_io(self):
        result, _, writer = self.transfer(b"data", "none")
        self.assertEqual((result, writer.getvalue(), self.events), (0, b"", []))

    def test_close_delimited(self):
        result, _, writer = self.transfer(b"abcdefg", "close_delimited", reader_limit=2, writer_limit=1)
        self.assertEqual((result, writer.getvalue()), (7, b"abcdefg"))
        self.assertTrue(all(size <= 3 for action, size in self.events if action == "read"))

    def test_declared_trailer_rejected_before_io(self):
        for kind, length in (("none", None), ("content_length", 3), ("chunked", None), ("close_delimited", None)):
            with self.subTest(kind=kind):
                reader, writer = RecordingReader(b"data", self.events), RecordingWriter(self.events)
                with self.assertRaises(BodyFramingError):
                    stream_body(reader, writer, BodyFraming(kind, length, True), self.limits)
                self.assertEqual(self.events, [])

    def test_invalid_api_arguments_before_io(self):
        framings = (BodyFraming("content_length", -1, False), BodyFraming("content_length", True, False),
                    BodyFraming("content_length", None, False), BodyFraming("none", 0, False),
                    BodyFraming("chunked", 1, False), BodyFraming("close_delimited", 1, False),
                    BodyFraming("unknown", None, False))
        cases = [(framing, self.limits) for framing in framings]
        cases += [(BodyFraming("none", None, False), limits) for limits in
                  (LimitsConfig(0, 1, 1), LimitsConfig(-1, 1, 1), LimitsConfig(1, 1, 0),
                   LimitsConfig(1, 1, -1), LimitsConfig(True, 1, 1), LimitsConfig(1, 1, True))]
        for framing, limits in cases:
            with self.subTest(framing=framing, limits=limits):
                reader, writer = RecordingReader(b"data", self.events), RecordingWriter(self.events)
                with self.assertRaises(ValueError):
                    stream_body(reader, writer, framing, limits)
                self.assertEqual(self.events, [])

    def test_reader_and_writer_errors_propagate(self):
        for operation in ("read", "readline", "write"):
            error = TimeoutError(operation)
            class FailingReader(io.BytesIO):
                def read(self, size=-1):
                    if operation == "read":
                        raise error
                    return super().read(size)
                def readline(self, size=-1):
                    if operation == "readline":
                        raise error
                    return super().readline(size)
            class FailingWriter(io.BytesIO):
                def write(self, data):
                    raise error
            reader = FailingReader(b"1\r\na\r\n0\r\n\r\n" if operation == "readline" else b"abc")
            writer = FailingWriter() if operation == "write" else io.BytesIO()
            framing = BodyFraming("chunked", None, False) if operation == "readline" else BodyFraming("content_length", 3, False)
            with self.subTest(operation=operation), self.assertRaises(TimeoutError) as caught:
                stream_body(reader, writer, framing, self.limits)
            self.assertIs(caught.exception, error)

    def test_does_not_close_or_flush(self):
        class NoFlushWriter(io.BytesIO):
            def flush(self):
                raise AssertionError("flush called")
        reader, writer = io.BytesIO(b"abc"), NoFlushWriter()
        self.assertEqual(stream_body(reader, writer, BodyFraming("content_length", 3, False), self.limits), 3)
        self.assertFalse(reader.closed)
        self.assertFalse(writer.closed)
