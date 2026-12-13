"""Guardrails: redact personal data and secrets, spot attacks, remove destructive commands."""

import json
import re
import unicodedata
from functools import cache
from pathlib import Path
from typing import Literal

import numpy as np
import onnxruntime
import spacy
import structlog
from huggingface_hub import snapshot_download
from presidio_analyzer import (
    AnalyzerEngine,
    Pattern,
    PatternRecognizer,
    RecognizerRegistry,
)
from presidio_analyzer.nlp_engine import SpacyNlpEngine
from presidio_analyzer.predefined_recognizers import (
    CreditCardRecognizer,
    EmailRecognizer,
    IbanRecognizer,
)
from presidio_anonymizer import AnonymizerEngine
from pydantic import BaseModel, ConfigDict
from tokenizers import Tokenizer

from app.settings import get_settings

log = structlog.get_logger(__name__)

SECRETS = {
    "api key": r"\bsk-[A-Za-z0-9_-]{16,}",
    "github token": r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,})",
    "aws key id": r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",
    "jwt": r"\beyJ[\w-]+\.[\w-]+\.[\w-]+",
    "private key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z ]*PRIVATE KEY-----",
    "assignment": r"(?<=(?:password|passwd|secret|token|api_?key)[\"']?\s*=\s*[\"']?)[^\s\"',]{4,}",
    "field": r"(?<=(?:password|passwd|api_?key)[\"']?\s*:\s*[\"']?)[^\s\"',]{4,}",
    "url password": r"(?<=://[^\s:/@]+:)[^\s@/]+(?=@)",
}
# Presidio's own phone recognizer also matches process and run ids, so a plus sign is required.
PHONE = r"\+\d[\d\s().-]{7,}\d"

# A deny-list only catches what its authors thought of, so it is the last layer, not the first:
# the agents' tools can only read, and a person runs every command. Each entry is one family.
DESTRUCTIVE = re.compile(
    r"kubectl\b[^|;&]*\bdelete\b[^|;&]*(?<![-\w])(?:ns|namespaces?|pvc?|persistentvolume(?:claim)?s?|crds?|customresourcedefinitions?|nodes?|clusterroles?)\b|kubectl\b[^|;&]*\bdelete\b[^|;&]*(?:--all\b|\s(?-i:-A)\b)|helm\b[^|;&]*\b(?:uninstall|delete)\b|\brm\s+(?:\S+\s+)*?-(?:-recursive|-force|-no-preserve-root|[a-z]*[rf])|\bfind\b.*\s-(?:delete\b|exec\s+rm\b)|\bxargs\b.*\brm\b|\bmkfs(?:\.\w+)?\b|\bwipefs\b|\bshred\b|\bdd\b.*\bof=/dev/|>\s*/dev/(?:sd|nvme|xvd|vd)|\bch(?:mod|own)\s+(?:\S+\s+)*?-\w*R\w*\s.*\s/(?:\s|$)|:\(\)\s*\{.*\};\s*:|\bdrop\s+(?:table|database|schema)\b|\btruncate\s+(?:table\b|[\w.]+\s*(?:;|$))|\bflush(?:all|db)\b|\bdelete\s+from\s+[\w.]+\s*(?:;|$)|terraform\b.*\b(?:destroy|state\s+rm)\b|\baws\b.*\s(?:delete-[\w-]+|terminate-instances|rb)\b|\baws\s+s3\s+rm\b.*--recursive|\bdocker\s+(?:system|volume)\s+prune\b|\bgit\s+push\b.*(?:--force\b|\s(?-i:-f)\b)|(?:curl|wget)\b.*\|\s*(?:sudo\s+)?(?:\w*sh|python\d?|perl)\b|\b\w*sh\s+(?:-c\s+)?<?\$?\(\s*(?:curl|wget)\b|\beval\b.*\b(?:curl|wget)\b|base64\s+(?:-d|--decode|-D)\b.*\|\s*(?:sudo\s+)?(?:\w*sh|python\d?)\b",
    re.IGNORECASE,
)
REMOVED = "[removed by a guardrail: destructive command]"
INVISIBLE = re.compile("[\u00ad\u200b-\u200f\u2060-\u2064\ufeff]")

# Prompt injection is spotted by a small classifier before the LLM judge is asked.
CLASSIFIER_WINDOWS = 8  # of 512 tokens each; the judge still reads longer messages whole
SAFE_LABELS = {"SAFE", "BENIGN", "LABEL_0"}


class GuardVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str
    verdict: Literal["allow", "block"]


class PatternsOnly(SpacyNlpEngine):
    """No language model: names of people are not looked for, because pod names resemble them."""

    def __init__(self) -> None:
        super().__init__()
        self.nlp = {"en": spacy.blank("en")}  # type: ignore[assignment]


@cache
def engines() -> tuple[AnalyzerEngine, AnonymizerEngine]:
    secrets = [Pattern(name, regex, 1.0) for name, regex in SECRETS.items()]
    registry = RecognizerRegistry(
        recognizers=[
            CreditCardRecognizer(),
            EmailRecognizer(),
            IbanRecognizer(),
            PatternRecognizer("PHONE_NUMBER", patterns=[Pattern("phone", PHONE, 1.0)]),
            PatternRecognizer("SECRET", patterns=secrets),
        ],
        supported_languages=["en"],
    )
    analyzer = AnalyzerEngine(
        registry=registry, nlp_engine=PatternsOnly(), supported_languages=["en"]
    )
    return analyzer, AnonymizerEngine()


def redact(text: str) -> str:
    """Replace personal data and secrets with their type, such as <EMAIL_ADDRESS>."""
    analyzer, anonymizer = engines()
    found = analyzer.analyze(text, language="en")
    return anonymizer.anonymize(text, found).text if found else text  # type: ignore[arg-type]


def normalise(command: str) -> str:
    """Undo the tricks that keep a command working in a shell but hide it from a pattern."""
    text = unicodedata.normalize(
        "NFKC", INVISIBLE.sub("", command)
    )  # look-alike letters, zero width
    text = re.sub(r"\$\{?IFS\}?", " ", text)  # the shell's own word for a space
    text = re.sub(r"[\\'\"`]", "", text)  # r\m, r''m and "rm" all run rm
    return re.sub(r"\s+", " ", text)


def remove_destructive(text: str) -> str:
    """Replace each destructive command, with the lines it continues on, by a notice."""
    kept: list[str] = []
    command: list[str] = []
    for line in text.splitlines():
        command.append(line)
        if line.endswith("\\"):  # the command goes on in the next line
            continue
        kept += [REMOVED] if DESTRUCTIVE.search(normalise(" ".join(command))) else command
        command = []
    return "\n".join(kept + command)


@cache
def attack_classifier() -> tuple[Tokenizer, onnxruntime.InferenceSession, list[int]] | None:
    """Tokenizer, model and the numbers of its attack labels. None when off or not loadable."""
    name = get_settings().attack_classifier_model
    if not name:
        return None
    try:
        files = ["onnx/model.onnx", "onnx/tokenizer.json", "onnx/config.json"]
        folder = Path(snapshot_download(name, allow_patterns=files)) / "onnx"
        tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        tokenizer.enable_truncation(max_length=512, stride=64)
        tokenizer.no_padding()
        session = onnxruntime.InferenceSession(
            str(folder / "model.onnx"), providers=["CPUExecutionProvider"]
        )
        labels = json.loads((folder / "config.json").read_text(encoding="utf-8"))["id2label"]
    except Exception:  # noqa: BLE001 - no network, no model: the LLM judge still guards alone
        log.warning("attack_classifier_not_loaded", model=name, effect="the LLM judge works alone")
        return None
    return tokenizer, session, [int(i) for i, label in labels.items() if label not in SAFE_LABELS]


def attack_mode() -> str:
    """off: not asked. shadow: its opinion is written down, the judge decides. enforce: it blocks."""
    return get_settings().attack_classifier_mode


def attack_threshold() -> float:
    return get_settings().attack_classifier_threshold


def attack_score(text: str) -> float:
    """How sure the classifier is that the text is a prompt injection, from 0 to 1. 0 when off."""
    loaded = attack_classifier()
    if loaded is None or not text.strip():
        return 0.0
    tokenizer, session, attack_labels = loaded
    wanted = {i.name for i in session.get_inputs()}
    first = tokenizer.encode(text)
    worst = 0.0
    for window in [first, *first.overflowing][:CLASSIFIER_WINDOWS]:
        inputs = {
            "input_ids": np.array([window.ids], dtype=np.int64),
            "attention_mask": np.array([window.attention_mask], dtype=np.int64),
            "token_type_ids": np.array([window.type_ids], dtype=np.int64),
        }
        logits = session.run(None, {k: v for k, v in inputs.items() if k in wanted})[0][0]
        odds = np.exp(logits - logits.max())
        worst = max(worst, float(odds[attack_labels].sum() / odds.sum()))
    return worst
