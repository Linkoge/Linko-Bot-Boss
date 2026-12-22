"""Find actual credentials in Wiki Markdown while allowing prose, setting names and placeholders.

Stricter shared detection (`push_diagnosis.ASSIGNMENT`) stays as it is for redaction. A note is refused only for a
value, and the finding carries a line number and a kind, never the value.
"""
import re

from .push_diagnosis import PEM_BLOCK, SECRET_PATTERNS, USERINFO

# A credential word to the end of its name, a closing quote or Markdown emphasis, then the separator.
NAME = re.compile(
    r"((?:key|token|secret|passw(?:or)?d|passphrase|credential)[\w.-]{0,40})"
    r"[\"'`*\])]{0,4}(\s{0,8}(?:=>|==?|:=?)(?!//))(?:[*_]{1,3}(?=\s|$))?", re.I)
# The start of that name. It is matched backwards from the credential word to keep the scan linear.
PREFIX = re.compile(r"(?:\b(?:api|access|private|auth|signing|encryption|master|deploy|ssh|account|service) )?[\w.-]*$",
                    re.I)
MAX_VALUE = 400
# These hold a credential itself. Other names, such as max_tokens, keywords or token_url, need a random-looking value.
CREDENTIAL = re.compile(
    r"passw(?:or)?d|passphrase|secret(?!ar)|credential|token(?!s|i[sz])|"
    r"(?:api|access|private|auth|signing|encryption|master|deploy|ssh|account|service)[-_. ]?key", re.I)
METADATA = re.compile(
    r"(?:[-_.]|(?<=[a-z])(?=[A-Z]))(?i:name|id|type|policy|ur[li]|path|file|dir|length|size|ttl|expiry|expires|helper|"
    r"store|provider|env|count|limit|field|rotation|manager|version|hash|algorithm)$|(?i:less)$")
WORD = r"[^\W\d_]+(?:['’-][^\W\d_]+)*"
PLAIN = re.compile(WORD + r"[.,;!?]?")
REFERENCE = re.compile(
    r"\$[A-Za-z_]\w*|\$\{\w+(?::?\?[^}]*|:?-)?\}|\$\(.*\)|\$?\{\{.*\}\}|%\w+%|<[^<>]+>|\[[A-Za-z _-]+\]|"
    r"(?:os\.environ|process\.env|import\.meta\.env|env|secrets|vars?|config|settings|self)[.\[][\w.\"'\[\]]+|"
    r"(?:await )?[A-Za-z_][\w.]*\([^()]*\)|[A-Z]+(?:_[A-Z]+)+")
LITERAL = re.compile(
    r"[-+]?\d{1,15}(?:[.,:/_-]\d{1,6}){0,5}(?:[%+]|[a-z]{1,7})?|[*xX.•…_-]{3,}|…|"
    r"(?i:true|false|yes|no|on|off|enabled|disabled|none|null|nil|undefined|unset|empty|blank|to-?do|tb[da]|n/a|na|"
    r"required|optional|missing|hidden|masked|private|set|default|value|any|unknown|expired|rotated|revoked|"
    r"str|string|text|int|integer|bytes|bool|boolean|number|object|bearer|basic|ed25519|rsa|ecdsa|jwt|oauth2?|bcrypt|argon2(?:id)?|above|below|here|"
    r"vault|keychain|env|environment|1password|bitwarden|lastpass|keepass(?:xc)?|"
    r"redacted|removed|omitted|placeholder|change[-_ ]?(?:me|this)|"
    r"(?:your|example|sample|dummy|fake|insert|enter|replace|put|paste)[a-z]*(?:[-_ ][a-z]+)*|"
    r"(?:[a-z]+[-_])*(?:password|token|secret|key|credential)s?(?:[-_][a-z]+)*)")
LOCATION = re.compile(r"(?:https?://|~?/|\.{1,2}/|\[[^\]]*\]\()\S*")


def random(text):
    """Whether any run mixes letters and digits, or upper and lower case, the way generated values do."""
    for run in re.findall(r"[A-Za-z0-9]{8,}", text):
        kinds = "".join("d" if c.isdigit() else "u" if c.isupper() else "l" for c in run)
        if (len(re.findall(r"(?<=d)[ul]|(?<=[ul])d", kinds)) >= 2
                or len(run) >= 12 and len(re.findall(r"(?<=l)u", kinds)) >= 4):
            return True
    return False


def harmless(value):
    """A placeholder, reference, boolean or number in place of a credential."""
    if random(value):
        return False
    trimmed = value.rstrip(".,;:!?)]}")
    return not trimmed or any(p.fullmatch(text) for p in (REFERENCE, LITERAL, LOCATION) for text in (value, trimmed))


def assigned(line, match):
    """Whether this assignment on the line carries a value that must not be saved."""
    name = PREFIX.search(line[max(0, match.start() - 60):match.start()])[0] + match[1]
    rest = line[match.end():match.end() + MAX_VALUE]
    strong = CREDENTIAL.search(name) and not METADATA.search(name)
    quoted = False
    # `API_KEY=` inside code or quotes ends at the closing mark, whatever prose follows.
    for mark in "`\"":
        if line[:match.start(2)].count(mark) % 2 and mark in rest:
            rest, quoted = rest.split(mark, 1)[0], True
    spaced = rest[:1].isspace()
    rest = rest.strip()
    if rest[:1] in {'"', "'", "`"}:
        rest, quoted = rest[1:].split(rest[0], 1)[0].strip(), True
    else:
        rest = re.split(r"\s#|\s//|\s<!--", " " + rest, maxsplit=1)[0].strip()
    if not rest:
        return False
    if not strong:
        return random(rest.split()[0])
    # `&` starts the next form or query field, which is matched as its own assignment.
    words = re.split(r"&(?=\w+=)", rest)[0].split() or [""]
    if REFERENCE.match(rest) and harmless(rest):
        return False
    if harmless(words[0]):
        return any(random(word) and not LOCATION.match(word) for word in words[1:])
    # "Password: ask the owner" is prose. "password = swordfish" is a value, and so is any single word.
    # In "Set API_KEY= in .env" the value is empty and the sentence goes on.
    empty = match[2] == "=" and spaced
    sentence = len(words) > 1 and (PLAIN.fullmatch(words[1]) or len(words) > 2 and harmless(words[1]))
    prose = empty or match[2].strip().startswith(":") and sentence
    return not (prose and not quoted and PLAIN.fullmatch(words[0]) and not random(rest))


def embedded(url):
    """Whether a URL's user part carries a credential. `git@` and variable references do not."""
    user, colon, password = url.partition("://")[2][:-1].partition(":")
    value = password if colon else user
    return not (REFERENCE.fullmatch(value) and not random(value) or not colon and user == "git")


def find(text):
    """The (line number, kind) of the first credential, or None."""
    def number(position):
        return text.count("\n", 0, position) + 1

    if match := PEM_BLOCK.search(text):
        return number(match.start()), "a PEM key or certificate block"
    for kind, pattern in SECRET_PATTERNS:
        if match := pattern.search(text):
            return number(match.start()), f"a value shaped like a {kind}"
    for match in USERINFO.finditer(text):
        if embedded(match[0]):
            return number(match.start()), "a URL with embedded credentials"
    lines = text.split("\n")
    for index, line in enumerate(lines):
        for match in NAME.finditer(line):
            if not line[match.end():].strip(" \t\r`\"'|>"):
                # A value may sit alone on the line below its name.
                for after in range(index + 1, min(index + 4, len(lines))):
                    if following := lines[after].strip(" \t\r-*`\"'"):
                        if (len(following.split()) == 1 and not LOCATION.match(following)
                                and not NAME.search(following) and random(following)):
                            return after + 1, "a value on the line after a credential setting"
                        break
            if assigned(line, match):
                return index + 1, "a value assigned to a credential setting"
    return None
