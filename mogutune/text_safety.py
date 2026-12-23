# Copyright (c) 2026 Milkeyyy

import re

_MARKDOWN_ESCAPE_RE = re.compile(r"([\\*_~`|>\[\]<])")
_FENCE_RE = re.compile(r"`+")


def escape_markdown(text: str) -> str:
	"""外部由来の文字列を Discord の Markdown として解釈されないようエスケープする"""
	normalized = " ".join(text.splitlines())
	return _MARKDOWN_ESCAPE_RE.sub(r"\\\1", normalized)


def escape_inline_code(text: str) -> str:
	"""インラインコード内に置く文字列を1行化し、コードスパンを壊すバッククォートを置換する"""
	normalized = " ".join(text.splitlines())
	return normalized.replace("`", "'")


def code_block(text: str) -> str:
	"""本文中のバッククォート連続より長いフェンスでコードブロックを囲む"""
	longest = max((len(match.group(0)) for match in _FENCE_RE.finditer(text)), default=0)
	fence = "`" * max(3, longest + 1)
	return f"{fence}\n{text}\n{fence}"


if __name__ == "__main__":
	assert escape_markdown("**bold** [x](https://evil) <@1>") == "\\*\\*bold\\*\\* \\[x\\](https://evil) \\<@1\\>"  # noqa: S101
	assert escape_markdown("a\nb") == "a b"  # noqa: S101
	assert escape_inline_code("曲名 (Official) `x`\ny") == "曲名 (Official) 'x' y"  # noqa: S101
	assert code_block("plain").startswith("```\n")  # noqa: S101
	assert code_block("a ``` b").startswith("````\n")  # noqa: S101
	assert code_block("a ```` b").startswith("`````\n")  # noqa: S101
	print("text_safety self-check passed")  # noqa: T201
