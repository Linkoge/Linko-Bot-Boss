"""Find confident secret values in Wiki Markdown. Saves refuse new ones and model-facing text masks them.

Only four kinds count: private key blocks, known token shapes, URLs with embedded credentials, and generated-looking
values assigned to a credential name. Ordinary words after such a name are prose. Shared redaction
(`push_diagnosis.redact`) stays stricter.
"""
import re

from .push_diagnosis import SECRET_PATTERNS

# A credential word to the end of its name, a closing quote or Markdown emphasis, then the separator.
NAME = re.compile(
    r"((?:key|token|secret|passw(?:or)?d|passphrase|credential)[\w.-]{0,40})"
    r"[\"'`*\])]{0,4}(\s{0,8}(?:=>|==?|:=?)(?!//))(?:[*_]{1,3}(?=\s|$))?", re.I)
# The start of that name. It is matched backwards from the credential word to keep the scan linear.
PREFIX = re.compile(r"(?:\b(?:api|access|private|auth|signing|encryption|master|deploy|ssh|account|service) )?[\w.-]*$",
                    re.I)
MAX_VALUE = 400
# These hold a credential itself, so any word after them may be the value. After other names, such as max_tokens,
# keywords or token_url, only the first word is checked.
CREDENTIAL = re.compile(
    r"passw(?:or)?d|passphrase|secret(?!ar)|credential|token(?!s|i[sz])|"
    r"(?:api|access|private|auth|signing|encryption|master|deploy|ssh|account|service)[-_. ]?key", re.I)
METADATA = re.compile(
    r"(?:[-_.]|(?<=[a-z])(?=[A-Z]))(?i:name|id|type|policy|ur[li]|path|file|dir|length|size|ttl|expiry|expires|helper|"
    r"store|provider|env|count|limit|field|rotation|manager|version|hash|algorithm)$|(?i:less)$")
LOCATION = re.compile(r"[\"'`<(*]*(?:https?://|~/|\.{1,2}/|/[a-z._-]+/|\[[^\]]*\]\()\S*")
WORD = re.compile(rf"(?P<location>{LOCATION.pattern})|\S+")
QUOTED = {mark: re.compile(rf"(?:\\.|[^{mark}\\])*") for mark in "\"'`"}
NEXT_FIELD = re.compile(r"[&;,](?=[\w.-]+=)")
USERINFO = re.compile(r"://([^/\s?#\"<>`]*)@")
REFERENCE = re.compile(r"\$\w+|\$?\{.*\}|\$\(.*\)|%\w+%|\W*")
KEY_START = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----")
KEY_END = re.compile(r"-----END [A-Z ]*-----")
KEY_DATA = re.compile(r"[A-Za-z0-9+/=]{24,}")
KEY_LINE = re.compile(r"[\s>]*(?:(?:Proc-Type|DEK-Info|Version|Comment):.*|[A-Za-z0-9+/=]*)\s*")
LINE = re.compile("[^\r\n\x85  ]+")
MARKER = re.compile(r"\[masked secret[^\]\n]*\]")


def random(text):
    """Whether any run changes between letters, digits and symbols as often as generated values do."""
    for run in re.findall(r"[A-Za-z0-9!@#$%^&*+=?~]{8,}", text):
        kinds = "".join("d" if c.isdigit() else "u" if c.isupper() else "l" if c.islower() else "s" for c in run)
        if not re.search("[ul]", kinds):
            continue
        digits = len(re.findall(r"(?<=d)[uls]|(?<=[uls])d", kinds))
        # Names such as argon2id and createAccessToken change less often.
        if digits >= 3 or len(run) >= 12 and sum(a != b for a, b in zip(kinds, kinds[1:])) >= 0.4 * len(run):
            return True
    return False


def private_keys(text):
    """Key blocks with content. The BEGIN line alone, as in instructions, is not a key."""
    starts = list(KEY_START.finditer(text))
    for index, match in enumerate(starts):
        limit = starts[index + 1].start() if index + 1 < len(starts) else len(text)
        if closing := KEY_END.search(text, match.end(), limit):
            body = text[match.end():closing.start()]
            if KEY_DATA.search(body) or re.match(r"\s*?(?:\n|\\n)", body) and re.search(r"\w", body):
                yield match.start(), closing.end()
                continue
        # Without its END line, a key runs to the last line that looks like key data.
        first, *lines = text[match.end():limit].split("\n")
        position = match.end() + len(first)
        end = position if KEY_DATA.search(first) else 0
        found = bool(end)
        for line in lines:
            if not KEY_LINE.fullmatch(line):
                break
            position += 1 + len(line)
            found |= bool(KEY_DATA.search(line))
            if line.strip():
                end = position
        if found:
            yield match.start(), end


def embedded(match):
    """The credential in a URL's user part. A user name alone and variable references are not one."""
    user, colon, password = match[1].partition(":")
    if random(user):
        return match.span(1)
    if colon and (random(password) or not REFERENCE.fullmatch(password)):
        return match.end(1) - len(password), match.end(1)
    return None


def assigned(line, match, end):
    """The generated-looking value of this assignment, searched up to the next one on the line."""
    name = PREFIX.search(line[max(0, match.start() - 60):match.start()])[0] + match[1]
    start = match.end()
    # `API_KEY=` inside code or quotes ends at the closing mark, whatever prose follows.
    for mark in "`\"":
        if line.count(mark, 0, match.start(2)) % 2 and (closing := line.find(mark, start, end)) >= 0:
            end = closing
    while start < end and line[start].isspace():
        start += 1
    quoted = QUOTED[line[start]].match(line, start + 1) if start < end and line[start] in QUOTED else None
    if quoted:
        start, end = quoted.span()
    elif field := NEXT_FIELD.search(line, start, min(end, start + MAX_VALUE)):
        end = field.start()
    strong = CREDENTIAL.search(name) and not METADATA.search(name)
    for word in WORD.finditer(line, start, min(end, start + MAX_VALUE)):
        if not word["location"] and random(word[0]):
            if quoted:
                return start, end
            whole = WORD.match(line, word.start(), end)  # A long value continues past the searched part.
            left = len(whole[0]) - len(whole[0].lstrip("-*_\"'`([{<|"))
            return whole.start() + left, whole.start() + len(whole[0].rstrip("\"'`*_)]}>|,.;:"))
        if not strong:
            break
    return None


def assignments(text):
    lines, offset, covered = text.split("\n"), 0, 0
    for index, line in enumerate(lines):
        names = list(NAME.finditer(line))
        for number, match in enumerate(names):
            if offset + match.start() < covered:
                continue
            limit = names[number + 1].start() if number + 1 < len(names) else len(line)
            if value := assigned(line, match, limit):
                covered = offset + value[1]
                yield offset + value[0], covered, "a value assigned to a credential setting"
            elif limit == len(line) and not line[match.end():].strip(" \t\r`\"'|>"):
                # A value may sit alone on the line below its name.
                below = offset + len(line) + 1
                for after in lines[index + 1:index + 4]:
                    if following := after.strip(" \t\r-*>`\"'"):
                        if (len(following.split()) == 1 and random(following) and not LOCATION.match(following)
                                and not NAME.search(following)):
                            start = below + after.index(following)
                            yield start, start + len(following), "a value on the line after a credential setting"
                        break
                    below += len(after) + 1
        offset += len(line) + 1


def spans(text):
    """Every confident secret as (start, end, kind), in order and without overlaps."""
    found = [(*span, "a private key block") for span in private_keys(text)]
    for kind, pattern in SECRET_PATTERNS:
        if kind != "private key":
            found += [(*match.span(), f"a value shaped like a {kind}") for match in pattern.finditer(text)]
    found += [(*span, "a URL with embedded credentials") for match in USERINFO.finditer(text)
              if (span := embedded(match))]
    found += assignments(text)
    merged = []
    for start, end, kind in sorted(found, key=lambda span: span[0]):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]), merged[-1][2])
        else:
            merged.append((start, end, kind))
    return merged


def find(text, known=""):
    """The (line number, kind) of the first secret that is not already in the known text, or None."""
    return next(((text.count("\n", 0, start) + 1, kind) for start, end, kind in spans(text)
                 if text[start:end] not in known), None)


def pieces(text):
    """Secrets split at line breaks, so masking keeps every line in place."""
    return [match.span() for start, end, _ in spans(text) for match in LINE.finditer(text, start, end)]


def marker(version, number):
    return f"[masked secret {version[-6:]}-{number}]"


def mask(text, version=""):
    """Replace secrets for the model. With a version, `unmask` can put each value back."""
    output, position = [], 0
    for number, (start, end) in enumerate(pieces(text), 1):
        output += [text[position:start], marker(version, number) if version else "[masked secret]"]
        position = end
    return "".join([*output, text[position:]])


def unmask(text, current, version):
    """Put the current note's values back where an edit repeats their markers."""
    if not MARKER.search(text):
        return text
    values = {marker(version, number): current[start:end] for number, (start, end) in enumerate(pieces(current), 1)}

    def value(match):
        if match[0] in values:
            return values[match[0]]
        if match[0] in current:
            return match[0]
        raise ValueError("Wiki edit repeats a masked secret that is not from the current version, so its value would "
                         "be lost. Read the note again and keep each marker exactly, or use append or insert, which "
                         "leave existing lines alone")

    return MARKER.sub(value, text)


def exposes(text, current):
    """Whether an edit moves a masked value to where it would no longer be masked."""
    before, after = mask(current), mask(text)
    return any(end - start >= 8 and current[start:end] in after and current[start:end] not in before
               for start, end in pieces(current))
