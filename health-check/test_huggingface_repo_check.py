import importlib.util
import pathlib
import unittest


def load_model_checker():
    checker_path = pathlib.Path(__file__).resolve().parent / "model-code-check.py"
    spec = importlib.util.spec_from_file_location("model_code_check", checker_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class TestHuggingFaceRepoEnforcement(unittest.TestCase):
    def test_missing_huggingface_repo_on_api_model_produces_error(self):
        mod = load_model_checker()
        checker = mod.ModelCodeChecker()
        checker._validate_model_entry(
            entry={
                "model_name": "test-org/test-model",
                "litellm_params": {
                    "model": "openai/test-org/test-model",
                    "api_base": "https://example.com/v1",
                    "api_key": "os.environ/TEST_KEY",
                },
                "model_info": {
                    "input_cost_per_token": 0.000001,
                    "output_cost_per_token": 0.000002,
                    "access_groups": ["api"],
                },
            },
            file_path="test.yaml",
            index=0,
            environments=["staging"],
        )
        errors = [i for i in checker.issues if i.severity == "ERROR" and i.category == "Metadata"]
        self.assertEqual(len(errors), 1)
        self.assertIn("huggingface_repo", errors[0].message)

    def test_valid_huggingface_repo_on_api_model_passes(self):
        mod = load_model_checker()
        checker = mod.ModelCodeChecker()
        checker._validate_model_entry(
            entry={
                "model_name": "test-org/test-model",
                "litellm_params": {
                    "model": "openai/test-org/test-model",
                    "api_base": "https://example.com/v1",
                    "api_key": "os.environ/TEST_KEY",
                },
                "model_info": {
                    "input_cost_per_token": 0.000001,
                    "output_cost_per_token": 0.000002,
                    "access_groups": ["api"],
                    "huggingface_repo": "test-org/Test-Model-8B",
                },
            },
            file_path="test.yaml",
            index=0,
            environments=["staging"],
        )
        errors = [i for i in checker.issues if i.severity == "ERROR" and i.category == "Metadata"]
        self.assertEqual(len(errors), 0)

    def test_chat_only_model_does_not_require_huggingface_repo(self):
        mod = load_model_checker()
        checker = mod.ModelCodeChecker()
        checker._validate_model_entry(
            entry={
                "model_name": "test-org/chat-only",
                "litellm_params": {
                    "model": "openai/test-org/chat-only",
                    "api_base": "https://example.com/v1",
                    "api_key": "os.environ/TEST_KEY",
                },
                "model_info": {
                    "access_groups": ["chat"],
                },
            },
            file_path="test.yaml",
            index=0,
            environments=["staging"],
        )
        errors = [i for i in checker.issues if i.severity == "ERROR" and i.category == "Metadata"]
        self.assertEqual(len(errors), 0)


if __name__ == "__main__":
    unittest.main()
