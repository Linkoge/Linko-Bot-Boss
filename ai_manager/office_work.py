"""Office mode (every instance but Main): how big a request is, who does it, and the one-message "O" (Opus) button.

Size is measured, never guessed by the model: the estimator, the readers and the small/large threshold are the Office
worker's own tool (harnesses/office/tools/office.py). Uploaded files are measured in a bounded child process, once.
The writing rules the manager follows are the section of the Office worker's prompt, not a copy.
"""
import importlib.util
import json
import os
import re
import subprocess
import sys

from . import harness, model_settings, writing

SIZE = "attachment_size:"  # settings key prefix, + attachment id: {"tokens"} or {"not_measured": reason}
OPUS = "execution_opus:"  # + manager execution id: this turn and every task it delegates run on Opus at low effort
MANY_FILES = 4
IMAGE_TOKENS = 1600  # a photo the model sees natively costs about this much
MEASURE_SECONDS = 30
TOOL = harness.BUILTIN_DIR / "office" / "tools" / "office.py"
# Uploads are untrusted: a document that unpacks without end hits these limits, never the service.
BOUNDED = ("import resource,runpy,sys\n"
           "resource.setrlimit(resource.RLIMIT_AS,(2<<30,2<<30))\n"
           "resource.setrlimit(resource.RLIMIT_CPU,(20,20))\n"
           "sys.argv=sys.argv[1:]\n"
           "runpy.run_path(sys.argv[0],run_name='__main__')\n")


def _load():
    spec = importlib.util.spec_from_file_location("linko_office_tool", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = _load()
HEAVY_TOKENS = tool.SMALL_TOKENS


# Size ----------------------------------------------------------------------------------------------------------------
def measure_file(item):
    """The size of one attachment reference (Attachments.reference), or the plain reason it has none."""
    if item.get("native_image"):
        return {"tokens": IMAGE_TOKENS}
    path = item.get("text_path") or item["path"]
    if str(path).endswith(".docx"):
        return {"not_measured": "the text of this Word file could not be extracted"}
    try:
        done = subprocess.run([sys.executable, "-I", "-c", BOUNDED, str(TOOL), "measure", str(path)],
                              capture_output=True, text=True, timeout=MEASURE_SECONDS, stdin=subprocess.DEVNULL,
                              env={"PATH": os.environ.get("PATH", os.defpath), "LANG": "C.UTF-8"})
        info = json.loads(done.stdout.splitlines()[0]) if done.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        info = None
    if not info:
        return {"not_measured": "no text could be read from this file"}
    if info["scanned"] or not info["words"]:
        return {"not_measured": "scanned or image-only: it has no readable text without OCR"}
    return {"tokens": info["tokens"]}


def file_size(db, item):
    return db.setting(SIZE + item["id"]) or {"not_measured": "not measured yet"}


def request_size(db, text, items):
    """What the manager is told about one owner message: measured sizes and the resulting handling."""
    files = [{"name": item["name"], **file_size(db, item)} for item in items]
    message = tool.estimate_tokens(text) if text.strip() else 0
    total = message + sum(f.get("tokens", 0) for f in files)
    documents = [item for item in items if not item.get("native_image")]
    handling = ("heavy" if total >= HEAVY_TOKENS or len(documents) >= MANY_FILES
                else "not_measured" if any("not_measured" in f for f in files) else "light")
    return {"message_tokens": message, **({"files": files} if files else {}), "total_tokens": total, "handling": handling}


# What the manager is told --------------------------------------------------------------------------------------------
def writing_rules():
    """The writing section of the Office worker's prompt: the one source of these rules."""
    return re.search(r"^# Writing style.*?(?=^# |\Z)", harness.builtin("office").prompt, re.M | re.S)[0].strip()


def context(db, project_id):
    claude = model_settings.effective_worker_provider(db, project_id) == "claude"
    return {
        "who_does_it": (
            "Letters, rewrites, translation or analysis of short text whose result is a chat reply: do it yourself, here. "
            "The text you write for the owner follows writing_rules and writing_style; your ordinary chat replies need not. "
            "request_size is the application's measurement of the owner's message and its files; chat_files has the size of "
            "earlier files. Never guess a size. "
            f"Heavy (about {HEAVY_TOKENS} tokens of source or more, or {MANY_FILES} or more files): delegate with harness "
            "'office'. not_measured: it is not light; tell the owner which file has no measured size and why, then "
            "delegate it to 'office', or for a scan first ask whether to run OCR. Files in the project folder are not "
            "measured: when the work needs all of one and read_document does not reach its end in the first pages, delegate. "
            "A finished file is always delegated to 'office', however small: you cannot write files."
            + (" For 'office' omit model and effort unless the owner names them: the application uses Opus at low effort "
               "for the writing and Sonnet for reading the chunks." if claude else "")),
        "writing_rules": writing_rules(),
        "writing_style": writing.prompt(db),
    }


# The O button --------------------------------------------------------------------------------------------------------
def opus_state(db, project_id):
    """Whether the button may be used here. It never switches the provider the owner selected."""
    if model_settings.active(db, project_id) == model_settings.effective_worker_provider(db, project_id) == "claude":
        return {"available": True}
    return {"available": False, "reason": "Opus needs Claude as the selected provider"}


def marked(db, execution_id):
    return bool(execution_id and db.setting(OPUS + str(execution_id)))
