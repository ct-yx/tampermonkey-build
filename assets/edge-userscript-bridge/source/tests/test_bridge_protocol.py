import base64
import hashlib
import http.client
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock


BRIDGE_PATH = Path(__file__).parents[1] / "bridge" / "tm_bridge.py"
SPEC = importlib.util.spec_from_file_location("tm_bridge", BRIDGE_PATH)
assert SPEC and SPEC.loader
bridge = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bridge)


class Stream:
    def __init__(self, data=b""):
        self.buffer = io.BytesIO(data)


class TestBridgeProtocol(unittest.TestCase):
    def test_read_native_message_handles_fragmented_reads(self):
        payload = bridge.encode_json_bytes({"type": "response", "id": "x", "response": {"ok": True}})
        raw = len(payload).to_bytes(4, "little") + payload

        class Fragmented(io.BytesIO):
            def read(self, size=-1):
                return super().read(1 if size and size > 1 else size)

        stream = type("S", (), {"buffer": Fragmented(raw)})()
        self.assertEqual(bridge.read_native_message(stream)["response"], {"ok": True})

    def test_large_payload_round_trips_as_bounded_chunks(self):
        value = "x" * 1_016_658
        request = {"method": "userscripts", "action": "patch", "path": "source", "value": value}
        encoded = bridge.encode_chunk_payload(request)
        chunks = [
            encoded[offset : offset + bridge.MAX_NATIVE_CHUNK_BASE64_CHARS]
            for offset in range(0, len(encoded), bridge.MAX_NATIVE_CHUNK_BASE64_CHARS)
        ]
        self.assertGreater(len(chunks), 1)
        self.assertLessEqual(len(chunks), bridge.MAX_NATIVE_CHUNKS)
        for index, chunk in enumerate(chunks):
            message = {
                "type": "request_chunk",
                "id": "large",
                "chunkIndex": index,
                "chunkCount": len(chunks),
                "encoding": "base64-json",
                "chunk": chunk,
            }
            self.assertLessEqual(len(bridge.encode_json_bytes(message)), bridge.MAX_NATIVE_MESSAGE_BYTES)
        self.assertEqual(bridge.decode_chunk_payload("".join(chunks)), request)

    def test_bridge_reassembles_response_chunks(self):
        instance = mock.Mock()
        native = bridge.Bridge(io.TextIOWrapper(io.BytesIO()), io.TextIOWrapper(io.BytesIO()), instance)
        event = __import__("threading").Event()
        native.pending["response-id"] = {"event": event, "response": None, "chunks": {}, "chunkCount": None}
        response = {"value": "用户脚本" * 300000, "lastModified": 123}
        encoded = bridge.encode_chunk_payload(response)
        chunks = [encoded[offset : offset + bridge.MAX_NATIVE_CHUNK_BASE64_CHARS] for offset in range(0, len(encoded), bridge.MAX_NATIVE_CHUNK_BASE64_CHARS)]
        for index, chunk in reversed(list(enumerate(chunks))):
            native.receive({
                "type": "response_chunk",
                "id": "response-id",
                "chunkIndex": index,
                "chunkCount": len(chunks),
                "encoding": "base64-json",
                "chunk": chunk,
            })
        self.assertTrue(event.is_set())
        self.assertEqual(native.pending["response-id"]["response"], response)

    def test_patch_result_includes_verified_metadata(self):
        instance = mock.Mock()
        native = bridge.Bridge(io.TextIOWrapper(io.BytesIO()), io.TextIOWrapper(io.BytesIO()), instance)
        value = "// ==UserScript==\n" + "x" * (900 * 1024)
        native._send_request_once = mock.Mock(side_effect=[
            {"messageId": "patch"},
            {"lastModified": 456, "value": value},
        ])
        result = native.send_request({"action": "patch", "path": "source", "value": value, "lastModified": 123})
        self.assertTrue(result["updated"])
        self.assertTrue(result["verified"])
        self.assertEqual(result["lastModified"], 456)
        self.assertEqual(result["sha256"], hashlib.sha256(value.encode()).hexdigest())

    def test_patch_conflict_does_not_trigger_readback(self):
        instance = mock.Mock()
        native = bridge.Bridge(io.TextIOWrapper(io.BytesIO()), io.TextIOWrapper(io.BytesIO()), instance)
        native._send_request_once = mock.Mock(return_value={"error": "lastModified mismatch"})

        result = native.send_request({"action": "patch", "path": "source", "value": "new", "lastModified": 123})

        self.assertEqual(result, {"error": "lastModified mismatch"})
        native._send_request_once.assert_called_once()

    def test_http_disconnect_is_reported_clearly(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            state.write_text(json.dumps({"port": 1234, "token": "token"}), encoding="utf-8")
            with mock.patch.object(bridge, "state_path", return_value=state), mock.patch.object(
                bridge.urllib_request,
                "urlopen",
                side_effect=http.client.RemoteDisconnected("remote closed"),
            ):
                with self.assertRaisesRegex(RuntimeError, "connection was interrupted"):
                    bridge.http_request("/api/userscripts", {"action": "list"})


if __name__ == "__main__":
    unittest.main()
