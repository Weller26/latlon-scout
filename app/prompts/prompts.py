from pathlib import Path

SOURCE_REQUEST_PROMPT = (
    Path(__file__).with_name("source_request.md").read_text(encoding="utf-8").strip()
)
SYSTEM_PROMPT = (
    Path(__file__)
    .with_name("default_system_prompt.md")
    .read_text(encoding="utf-8")
    .strip()
)
STRUCTURED_SYSTEM_PROMPT = SYSTEM_PROMPT + "\n\n" + (
    Path(__file__).with_name("structured_answer.md").read_text(encoding="utf-8")
).strip()
RUBRIC_JUDGE_PROMPT = (
    Path(__file__).with_name("rubric_judge.md").read_text(encoding="utf-8").strip()
)
