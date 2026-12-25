import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from codex_image_generator import server


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aZI0AAAAASUVORK5CYII="
)


class GenerateImageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.output = self.root / "generated" / "output.png"
        self.reference = self.root / "参考图.PNG"
        self.reference.write_bytes(PNG)

        config = patch.object(server, "get_proxy_config", return_value=("http://proxy/v1", "test-key"))
        config.start()
        self.addCleanup(config.stop)
        environment = patch.dict("os.environ", {"CODEX_PROXY_MODEL": ""})
        environment.start()
        self.addCleanup(environment.stop)
        post = patch.object(httpx.AsyncClient, "post")
        self.post = post.start()
        self.addCleanup(post.stop)
        self.post.return_value = self.image_response()

    @staticmethod
    def image_response(model="gpt-image-2.6-sunburst"):
        body = {
            "data": [{"b64_json": base64.b64encode(PNG).decode("ascii"), "revised_prompt": "revised"}],
        }
        if model is not None:
            body["model"] = model
        return httpx.Response(200, json=body)

    def test_text_only_remains_compatible(self):
        saved, revised = server.generate_image("海边灯塔", output_path=str(self.output))
        self.assertEqual(self.post.call_args.args[0], "http://proxy/v1/images/generations")
        self.assertEqual(self.post.call_args.kwargs["json"], {
            "model": "gpt-image-2.6-sunburst", "prompt": "海边灯塔",
            "size": "1024x1024", "quality": "high", "output_format": "png",
        })
        self.assertEqual(Path(saved).read_bytes(), PNG)
        self.assertEqual(revised, "revised")

    def test_reference_images_are_uploaded_in_order(self):
        other = self.root / "other.png"
        other.write_bytes(PNG + b"\x00")
        server.generate_image(
            "参考这两张图", output_path=str(self.output),
            reference_image_paths=[str(self.reference), str(other)],
        )
        self.assertEqual(self.post.call_args.args[0], "http://proxy/v1/images/edits")
        request = self.post.call_args.kwargs
        self.assertEqual(request["data"]["prompt"], "参考这两张图")
        self.assertEqual(request["data"]["model"], "gpt-image-2.6-sunburst")
        self.assertEqual(request["files"], [
            ("image[]", (path.name, path.read_bytes(), "image/png"))
            for path in (self.reference, other)
        ])
        self.assertEqual(self.output.read_bytes(), PNG)

    def test_empty_list_uses_text_only(self):
        server.generate_image("test", output_path=str(self.output), reference_image_paths=[])
        self.assertEqual(self.post.call_args.kwargs["json"]["prompt"], "test")

    def test_missing_reference_fails_before_request(self):
        with self.assertRaises(FileNotFoundError):
            server.generate_image("test", reference_image_paths=[str(self.root / "missing.png")])
        self.post.assert_not_called()

    def test_invalid_references_fail_before_request(self):
        empty = self.root / "empty.png"
        empty.touch()
        for value in ["image.png", [""], [None], [str(self.root / "file.txt")], [str(empty)]]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                server.generate_image("test", reference_image_paths=value)
        self.post.assert_not_called()

    def test_mcp_schema_exposes_reference_images(self):
        tool = asyncio.run(server.list_tools())[0]
        self.assertEqual(tool.inputSchema["properties"]["reference_image_paths"]["type"], "array")
        self.assertEqual(tool.inputSchema["required"], ["prompt"])

    def test_mcp_forwards_reference_images(self):
        references = [str(self.reference)]
        image = server.ImageResult(str(self.output), "", "gpt-image-2.6-sunburst")
        with patch.object(server, "_generate_single", return_value=image) as generate:
            result = asyncio.run(server.call_tool("generate_image", {
                "prompt": "test", "reference_image_paths": references,
            }))
        generate.assert_called_once_with(prompt="test", reference_image_paths=references)
        self.assertIn(str(self.output), result[0].text)
        self.assertIn(image.model, result[0].text)

    def test_batch_schema_exposes_parallel_tool(self):
        tools = asyncio.run(server.list_tools())
        batch = next(tool for tool in tools if tool.name == "generate_images")
        self.assertEqual(batch.inputSchema["properties"]["prompts"]["maxItems"], 20)
        self.assertEqual(batch.inputSchema["properties"]["max_parallel"]["maximum"], 20)

    def test_batch_generation_keeps_input_order_and_runs_in_parallel(self):
        active = 0
        peak = 0
        lock = threading.Lock()

        def fake_request(prompt, size, quality, output_path, references, deadline):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.03)
            with lock:
                active -= 1
            return server.ImageResult(str(output_path), f"revised {prompt}", "gpt-image-2.6-sunburst")

        with patch.object(server, "_request_image", side_effect=fake_request):
            results = server.generate_images(
                ["one", "two", "three", "four"],
                output_paths=[str(self.root / f"{index}.png") for index in range(4)],
                max_parallel=4,
            )

        self.assertGreaterEqual(peak, 2)
        self.assertEqual([result["index"] for result in results], [0, 1, 2, 3])
        self.assertEqual([result["revised_prompt"] for result in results], [
            "revised one", "revised two", "revised three", "revised four"
        ])

    def test_batch_rejects_more_than_twenty_prompts(self):
        with self.assertRaises(ValueError):
            server.generate_images(["test"] * 21)

    def test_requests_share_twenty_slots_across_calls(self):
        lock = threading.Lock()
        full = threading.Event()
        release = threading.Event()
        active = 0
        peak = 0

        async def fake_post(*args, **kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                if active == 20:
                    full.set()
            try:
                if not release.wait(8):
                    raise RuntimeError("test did not release slots")
                return self.image_response()
            finally:
                with lock:
                    active -= 1

        with patch.object(httpx.AsyncClient, "post", new=fake_post):
            with ThreadPoolExecutor(max_workers=3) as executor:
                first = executor.submit(server.generate_images, ["first"] * 12, output_dir=str(self.root))
                second = executor.submit(server.generate_images, ["second"] * 12, output_dir=str(self.root))
                single = executor.submit(server.generate_image, "single", output_path=str(self.output))
                try:
                    self.assertTrue(full.wait(8))
                    time.sleep(0.05)
                    self.assertEqual(peak, 20)
                finally:
                    release.set()
                results = first.result() + second.result()
                self.assertTrue(Path(single.result()[0]).is_file())
        self.assertEqual(len({result["output_path"] for result in results}), 24)
        self.assertEqual(peak, 20)

    def test_rejects_wrong_or_missing_model_without_retrying(self):
        for model in ("gpt-image-2-codex", None):
            with self.subTest(model=model):
                self.post.reset_mock()
                self.post.return_value = self.image_response(model)
                with self.assertRaisesRegex(RuntimeError, "已拒绝保存"):
                    server.generate_image("test", output_path=str(self.output))
                self.post.assert_awaited_once()
                self.assertFalse(self.output.exists())

    def test_accepts_a_dated_snapshot_of_requested_model(self):
        self.post.return_value = self.image_response("gpt-image-2.6-sunburst-2026-11-04")
        with patch.dict("os.environ", {"CODEX_PROXY_MODEL": "gpt-image-2.6-sunburst"}):
            result = server._generate_single("test", output_path=str(self.output))
        self.assertEqual(result.model, "gpt-image-2.6-sunburst-2026-11-04")

    def test_transient_error_retries_same_model_and_uses_retry_after(self):
        self.post.side_effect = [
            httpx.Response(429, headers={"Retry-After": "3"}),
            self.image_response(),
        ]
        with patch.object(server.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            server.generate_image("test", output_path=str(self.output))
        sleep.assert_awaited_once_with(3)
        self.assertEqual(self.post.await_count, 2)
        self.assertEqual(self.post.await_args_list[0], self.post.await_args_list[1])

    def test_model_not_found_does_not_retry_or_fallback(self):
        self.post.return_value = httpx.Response(404, json={"error": {"code": "model_not_found"}})
        with self.assertRaisesRegex(RuntimeError, "404.*model_not_found"):
            server.generate_image("test", output_path=str(self.output))
        self.post.assert_awaited_once()
        self.assertFalse(self.output.exists())

    def test_rejects_aliased_paths_and_preserves_existing_files(self):
        self.output.parent.mkdir()
        self.output.write_bytes(b"existing data")
        alias = self.output.parent / ".." / self.output.parent.name / self.output.name
        with self.assertRaisesRegex(ValueError, "重复路径"):
            server.generate_images(["a", "b"], output_paths=[str(self.output), str(alias)])
        with self.assertRaises(FileExistsError):
            server.generate_image("test", output_path=str(self.output))
        self.post.assert_not_called()
        self.assertEqual(self.output.read_bytes(), b"existing data")

    def test_cannot_overwrite_file_created_during_request(self):
        async def create_existing_file(*args, **kwargs):
            self.output.write_bytes(b"concurrent data")
            return self.image_response()

        self.post.side_effect = create_existing_file
        with self.assertRaises(FileExistsError):
            server.generate_image("test", output_path=str(self.output))
        self.assertEqual(self.output.read_bytes(), b"concurrent data")
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])

    def test_all_failed_batch_has_mcp_error(self):
        self.post.return_value = self.image_response("gpt-image-2-codex")
        result = asyncio.run(server.call_tool("generate_images", {
            "prompts": ["test"], "output_dir": str(self.root),
        }))
        self.assertTrue(result.isError)
        self.assertIn("成功 0 张，失败 1 张", result.content[0].text)

    def test_batch_reports_mixed_results_in_input_order(self):
        async def respond(url, *, json):
            if json["prompt"] == "first":
                return httpx.Response(400)
            return self.image_response()

        self.post.side_effect = respond
        result = asyncio.run(server.call_tool("generate_images", {
            "prompts": ["first", "second"], "output_dir": str(self.root),
        }))
        self.assertFalse(result.isError)
        message = result.content[0].text
        self.assertIn("成功 1 张，失败 1 张", message)
        self.assertLess(message.index("[1]"), message.index("[2]"))

    def test_job_deadline_limits_network_request_and_retries(self):
        async def slow_response(*args, **kwargs):
            await asyncio.sleep(5)
            return self.image_response()

        self.post.side_effect = slow_response
        with patch.object(server, "JOB_TIMEOUT_SECONDS", 0.1):
            with self.assertRaisesRegex(RuntimeError, "TimeoutError"):
                server.generate_image("test", output_path=str(self.output))
        self.post.assert_awaited_once()
        self.assertFalse(self.output.exists())

    def test_generated_config_sets_tool_timeout_above_job_deadline(self):
        self.assertIn("tool_timeout_sec = 1200", server.build_mcp_config())
        self.assertGreater(server.MCP_TOOL_TIMEOUT_SECONDS, server.JOB_TIMEOUT_SECONDS)


if __name__ == "__main__":
    unittest.main()
