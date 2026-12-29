"""The two serving helpers: the request and answer shapes, and the tokenizer fix."""
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path

INFERENCE = Path(__file__).resolve().parents[1] / "inference"


def load(name):
    spec = importlib.util.spec_from_file_location(name, INFERENCE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Ask(unittest.TestCase):
    tool = load("check_served_answers")

    def ask(self, answer):
        self.sent = []

        def urlopen(request, timeout):
            self.sent.append(request)
            return io.BytesIO(json.dumps(answer).encode())

        return self.tool.ask("https://api.example/", "key", "m1", "hello", urlopen=urlopen)

    def test_it_sends_a_list_and_returns_the_text_itself(self):
        self.assertEqual(self.ask({"outputs": ["complaint"], "usage": {}}), "complaint")
        request = self.sent[0]
        self.assertEqual(request.full_url, "https://api.example/v1/models/m1/predict")
        self.assertEqual(json.loads(request.data), {"inputs": ["hello"]})
        self.assertEqual(request.get_header("Authorization"), "Bearer key")

    def test_any_other_answer_is_an_error_and_not_a_low_score(self):
        for outputs in ([], ["a", "b"], [None]):
            with self.subTest(outputs=outputs), self.assertRaises(ValueError):
                self.ask({"outputs": outputs})


class Gguf(unittest.TestCase):
    tool = load("make_gguf")

    def test_only_the_list_form_is_removed(self):
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "tokenizer_config.json"
            config.write_text(json.dumps({"extra_special_tokens": ["<a>"], "keep": "é"}), encoding="utf-8")
            self.assertTrue(self.tool.drop_extra_special_tokens(Path(folder)))
            self.assertEqual(json.loads(config.read_text(encoding="utf-8")), {"keep": "é"})
            self.assertFalse(self.tool.drop_extra_special_tokens(Path(folder)))

    def test_the_publish_command_is_one_the_publisher_accepts(self):
        command = self.tool.publish_command("m1", "job-1", Path("m.gguf"), "0" * 64, "test")
        self.assertTrue(Path(command[2]).is_file())
        self.assertEqual(command[3:], ["publish", "--model-id", "m1", "--job-id", "job-1", "--gguf", "m.gguf", "--sha256", "0" * 64, "--mode", "test"])


if __name__ == "__main__":
    unittest.main()
