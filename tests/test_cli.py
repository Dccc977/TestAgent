"""CLI Runtime 参数测试。"""

from main import build_parser


def test_runtime_options_after_generate_command() -> None:
    args = build_parser().parse_args(
        [
            "generate",
            "--doc",
            "doc-1",
            "--runtime",
            "qoder_proxy",
            "--model",
            "qoder-cn",
            "--reasoning-effort",
            "high",
            "--context-window",
            "200000",
        ]
    )

    assert args.runtime == "qoder_proxy"
    assert args.model == "qoder-cn"
    assert args.reasoning_effort == "high"
    assert args.context_window == 200000


def test_models_command() -> None:
    args = build_parser().parse_args(["models", "--runtime", "qoder_proxy"])

    assert args.command == "models"
    assert args.runtime == "qoder_proxy"
