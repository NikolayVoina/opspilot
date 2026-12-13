"""Agent prompts: files in prompts/, or the version labelled `production` in Langfuse."""

import asyncio
import sys
from dataclasses import dataclass
from pathlib import Path

from langfuse import get_client
from langfuse.api import NotFoundError
from langfuse.model import TextPromptClient

from app.settings import get_settings

DIRECTORY = Path(__file__).parent.parent / "prompts"
# `judge` grades a sample of live reports (app/quality.py); the rest are the agents.
NAMES = ("guard", "router", "runbook", "diagnostics", "reporter", "judge")


@dataclass(frozen=True)
class Prompt:
    text: str
    # Set when the text came from Langfuse, so the model call can be linked to its version.
    langfuse: TextPromptClient | None = None


def local_prompt(name: str) -> str:
    return (DIRECTORY / f"{name}.md").read_text(encoding="utf-8").strip()


def langfuse_name(name: str) -> str:
    return f"opspilot-{name}"


async def load_prompt(name: str) -> Prompt:
    """The current prompt, from the local file if Langfuse is off or cannot be reached."""
    text = local_prompt(name)
    if get_settings().prompt_source == "langfuse":
        found = await asyncio.to_thread(
            get_client().get_prompt,
            langfuse_name(name),
            label="production",
            fallback=text,
            max_retries=0,
            fetch_timeout_seconds=3,
        )
        if not found.is_fallback:
            return Prompt(found.prompt, found)
    return Prompt(text)


def tagged(tag: str, text: str) -> str:
    """Wrap data in an XML tag that the data itself cannot close."""
    return f"<{tag}>\n{text.replace(f'</{tag}', f'<\\/{tag}')}\n</{tag}>"


def publish(label: str) -> None:
    """Give `label` to each prompt file's text in Langfuse, adding a version only if it is new."""
    langfuse = get_client()
    for name in NAMES:
        full_name, text = langfuse_name(name), local_prompt(name)
        for known in (label, "staging", "latest"):
            try:
                found = langfuse.get_prompt(full_name, label=known, cache_ttl_seconds=0)
            except NotFoundError:
                continue
            if found.prompt == text:
                if known != label:
                    langfuse.update_prompt(
                        name=full_name, version=found.version, new_labels=[label]
                    )
                    print(f"{full_name}: version {found.version} is now {label}")
                break
        else:
            created = langfuse.create_prompt(name=full_name, prompt=text, labels=[label])
            print(f"{full_name}: added version {created.version} as {label}")


if __name__ == "__main__":
    publish(sys.argv[1] if len(sys.argv) > 1 else "production")
