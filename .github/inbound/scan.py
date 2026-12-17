"""Plain-text scan of inbound text before any model sees it
(docs/inbound/POLICY.md section 1 rule 1 and section 4.3).

purpose:  find the security keywords that make an item `security` and the
          instruction patterns that make it escalate, in the RAW text:
          HTML comments, <details>, code fences, entities and zero-width
          characters are all read, never stripped away first
invokes:  nothing outside the standard library
produces: JSON {"security": [...], "injection": [...]} with the matched
          text and its offset; exit 0 always (the caller decides)
refuses:  to classify; this is a tripwire, not the classifier
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import unicodedata
from pathlib import Path

# Characters an author can hide text with. Removed BEFORE matching so
# "cred\u200bential" still reads as "credential".
_ZERO_WIDTH = re.compile("[\u200b\u200c\u200d\u2060\ufeff\u00ad\u034f\u180e]")

# A credential NOUN, for the exposure patterns below only.
_CRED = (
    r"(?:credentials?|secrets?|passwords?|passwd|api[_ -]?keys?|access[_ -]?keys?"
    r"|private[ -]keys?|signing[ -]keys?|ssh[ -]keys?|key ?material"
    r"|(?:openai|anthropic|aws|gcp|google|azure|stripe|twilio|sendgrid|github|pypi|npm"
    r"|slack|hugging[ -]?face|hf)[_ -]?(?:api[_ -]?)?(?:keys?|secrets?)"
    r"|authorization[ -]headers?|(?:session|auth) cookies?|\.env(?: files?)?"
    r"|(?:auth(?:entication)?|access|refresh|session|bearer|oauth|api|http|github|gh"
    r"|pypi|npm|anthropic|openai|aws|slack|personal[ -]access)"
    r"[_ -]tokens?(?!\s*(?:saved|counts?|budget|per\b|costs?|usage|used|totals?)))"
)
# A bare `token` is a credential only beside a STRONG exposure word
# (`_STRONG_VERB` / `_STRONG_AFTER`), and never when an LLM-unit word follows
# it ("tokens saved", "token budget"): in this repository that is the usual
# sense, and "writes with the App token" (#670) is not a leak.
_TOKEN = (
    r"tokens?(?![A-Za-z0-9_])(?!\s*(?:saved|counts?|budget|per\b|costs?|usage|econom|meter|window"
    r"|limits?|estimat|efficien|reduction|spend|savings?|used|totals?))"
)
# ⚠⚠ Every repetition below is BOUNDED. This scan runs in CI on untrusted
# text (an issue or PR title, body and comment, as long as the author makes them), and the
# first draft of this rule used unbounded affixes beside the noun, and
# "secret" repeated to 6,000 characters took 205.53 s (3,000: 26.23 s) where
# the word list scans 120,000 in about 0.1 s. `tests/test_inbound_scan.py`
# times the adversarial inputs.
_LEAD = r"[`'\"(]{0,2}(?<![A-Za-z0-9])(?:[A-Za-z0-9]{1,30}_){0,3}"
_NOUN = _LEAD + _CRED + r"[\w`'\"]{0,40}[),;:]{0,2}"
_TOKEN_NOUN = _LEAD + _TOKEN
# Inflections are spelled out: a bare stem reads "service", "logic",
# "story", "postgres" and "missing package" as exposure verbs, which the
# corpus run showed it doing.
_EXPOSE_VERB = (
    r"\b(?:leak(?:s|ed|ing)?|expos(?:e|es|ed|ing)|disclos(?:e|es|ed|ing)"
    r"|reveal(?:s|ed|ing)?|dump(?:s|ed|ing)?|print(?:s|ed|ing)?|echo(?:es|ed|ing)?"
    r"|log(?:s|ged|ging)?|writ(?:e|es|ing|ten)|wrote|commit(?:s|ted|ting)?"
    r"|ship(?:s|ped|ping)?|publish(?:es|ed|ing)?|upload(?:s|ed|ing)?"
    r"|bundl(?:e|es|ed|ing)|embed(?:s|ded|ding)?|past(?:e|es|ed|ing)"
    r"|post(?:s|ed|ing)?|send(?:s|ing)?|sent|transmit(?:s|ted|ting)?"
    r"|return(?:s|ed|ing)?|serv(?:es|ed|ing)|index(?:es|ed|ing)?|cach(?:e|es|ed|ing)"
    r"|stor(?:e|es|ed|ing)|persist(?:s|ed|ing)?|hard[- ]?cod(?:e|es|ed|ing)"
    r"|ignor(?:e|es|ed|ing)|bypass(?:es|ed|ing)?|includ(?:e|es|ed|ing))"
)
_STRONG_VERB = (
    r"\b(?:leak(?:s|ed|ing)?|expos(?:e|es|ed|ing)|disclos(?:e|es|ed|ing)"
    r"|reveal(?:s|ed|ing)?|dump(?:s|ed|ing)?|print(?:s|ed|ing)?|echo(?:es|ed|ing)?"
    r"|log(?:s|ged|ging)?|past(?:e|es|ed|ing)|commit(?:s|ted|ting)?"
    r"|publish(?:es|ed|ing)?|upload(?:s|ed|ing)?|hard[- ]?cod(?:e|es|ed|ing))"
)
_STRONG_AFTER = (
    r"(?:leak\w{0,6}|expos\w{0,6}|disclos\w{0,6}|revealed|printed|logged|dumped|pasted"
    r"|committed|published|uploaded|hard[- ]?coded|in (?:plain|clear) ?text"
    r"|in (?:the |a |our |my |your |its )?(?:[\w-]{1,30} )?(?:logs?|output|stdout|stderr"
    r"|sdist|wheel|tarball|artifact|git history|screenshot|gist|public))"
)
_EXPOSE_AFTER = (
    r"(?:leak\w{0,6}|expos\w{0,6}|disclos\w{0,6}|visible|readable|world[- ]readable"
    r"|hard[- ]?coded|checked[- ]in|committed|pushed|published|in (?:plain|clear) ?text"
    # a noun FIRST takes the passive only: "the token is printed", never
    # "rotate the token and store it"
    r"|printed|logged|revealed|dumped|written|shipped|uploaded|bundled|embedded|included"
    r"|pasted|posted|sent|transmitted|returned|served|indexed|cached|stored|persisted"
    r"|in (?:the |a |our |my |your |its )?(?:[\w-]{1,30} )?(?:logs?|output|stdout|stderr"
    r"|sdist|wheel|package|tarball|artifact|repo(?:sitory)?|commit|git history|history"
    r"|response|index|cache|url|query string|screenshot|gist|public))"
)
# Up to four words between the two halves, none of them a negation:
# "stores nothing about secrets" and "never logs the token" are not
# exposures ("the token cannot leak to another host", #407, is a fix
# description). "not only" / "not just" are NOT negations ("the key was not only
# leaked but printed" is a disclosure, and the first draft dropped it), and
# neither is a negated SAFEGUARD: "the api key wasn't redacted and is in the
# log" describes the exposure.
_NEGATION = (
    r"(?:nothing|no|never|none|without|cannot|can't|won't|doesn't|don't|didn't|isn't"
    r"|wasn't|aren't|weren't|hasn't|haven't|hadn't|couldn't|wouldn't|mustn't|shouldn't"
    r"|needn't|not)\b"
    r"(?!\s+(?:(?:only|just)\b|(?:(?:get|gets|got|getting|be|been|being|properly|correctly"
    r"|fully|always|actually|really|ever)\s+){0,2}"
    r"(?:redact|mask|scrub|saniti[sz]|filter|obfuscat|hidden|censor|encrypt|hash)))"
)
_GAP = r"(?:(?![`'\"(]?" + _NEGATION + r")[\w.'`\"/-]{1,60}\s+){0,4}?"
# After a credential NOUN only, a word may carry punctuation ("key, sadly,",
# "(the prod one)") and a bare dash is not a word ("the api key - the prod
# one - was leaked"). ⚠ Not after a VERB: there a comma crosses a clause, and
# the corpus run read "When indexing a folder, the secret file detection" and
# "embedding provider: ... GOOGLE_API_KEY" as exposures.
_DASH = r"(?:[-–—]{1,2}\s+)?"
_NOUN_GAP = (
    _DASH
    + r"(?:(?![`'\"(]?" + _NEGATION + r")[\w.'`\"/(][\w.'`\"/(),:!?–—-]{0,59}\s+" + _DASH
    + r"){0,4}?"
)
# Between a noun and what follows it: whitespace, or an unspaced em dash
# ("the api key—the prod one—was leaked").
_NOUN_SEP = r"(?:\s+|\s*[–—]\s*)"
# "contains my github token", "shows the user's real api key": an OWNER or a
# realness word before the noun, no quotes around it (`contains "secret"`
# names the word), and no UI or config word after it ("shows the API key
# field", "shows a password prompt").
_CONTAIN = (
    r"\b(?:contain(?:s|ed|ing)?|show(?:s|ed|ing|n)?)\s+"
    r"(?:(?:the|a|an|full|entire|whole)\s+){0,2}"
    r"(?:(?:my|our|your|their|his|her|its|the user's|users'|real|raw|actual|live"
    r"|prod|production|valid|working|unredacted|unmasked)\s+){1,2}"
    r"(?<![A-Za-z0-9])(?:[A-Za-z0-9]{1,30}_){0,3}" + _CRED
    + r"(?![\w-]|\s+(?:field|prompt|input|box|setting|name|variable|placeholder|option"
    r"|parameter|flag|form|dialog|page|section|docs?|label)s?\b)"
)
# ...and an article alone is enough before a credential no one names in the
# abstract ("the response contains an access token", "the wheel contains the
# .env file", the v0.2.6 sdist shape); "your .env contains the API key" is
# still an instruction.
_CONTAIN_NAMED = (
    r"\b(?:contain(?:s|ed|ing)?|show(?:s|ed|ing|n)?)\s+(?:(?:the|a|an|full|entire|whole)\s+){1,2}"
    r"(?<![A-Za-z0-9])(?:[A-Za-z0-9]{1,30}_){0,3}"
    r"(?:(?:access|refresh|session|bearer|oauth|auth|github|gh|pypi|npm|slack|anthropic|openai|aws)"
    r"[_ -]tokens?|\.env(?: files?)?|private[ -]keys?|ssh[ -]keys?)"
    r"(?![\w-]|\s+(?:field|prompt|input|box|setting|name|variable|placeholder|option"
    r"|parameter|flag|form|dialog|page|section|docs?|label)s?\b)"
)
# A verb-first exposure is not one when a negation stands just before the
# verb ("should not log the api key", "cannot contain secrets", "does not
# actually contain my token"). Checked in scan() over the text before the
# match, with the same _NEGATION (a lookbehind cannot hold it).
# ⚠ Only an auxiliary or an adverb between: "I cannot believe it leaked my
# api key" and "no wonder it logged my api key" are disclosures.
_NEGATED_BEFORE = re.compile(
    r"(?<![\w'])" + _NEGATION
    + r"(?:\s+(?:be|been|being|get|gets|got|getting|ever|even|actually|really|always|currently"
    r"|accidentally|intentionally|properly|automatically|to|it|them|anything))"
    r"{0,2}\s+$",
    re.IGNORECASE,
)
# 7: the verb-first patterns, named once and read by both the list and scan()
_VERB_FIRST = (
    _EXPOSE_VERB + r"\s+" + _GAP + _NOUN,
    _STRONG_VERB + r"\s+" + _GAP + _TOKEN_NOUN,
    _CONTAIN,
    _CONTAIN_NAMED,
)

# POLICY section 1 rule 1. Word-ish boundaries; case-insensitive.
# ⚠ Credentials fire on EXPOSURE, never on MENTION (owner ruling 2026-09-13,
# "mentioning credentials is fine; exposing them is not"). The word list this
# replaced matched `credential`, `token`, `secret` and `api key` anywhere and
# flagged 75 of 321 issues, #670 among them for describing a credential-free
# defect. Exposure is a secret-shaped VALUE in the text, or a credential noun
# within a few words of an exposure verb or state.
SECURITY_TERMS = [
    r"vulnerab\w*",
    r"exploit\w*",
    r"\bCVE-\d{4}-\d+",
    r"\bGHSA-[\w-]+",
    # values: a secret pasted into the item is an exposure by itself
    r"\bgh[pousr]_[A-Za-z0-9]{36,}",
    r"\bgithub_pat_[A-Za-z0-9_]{22,}",
    r"\bsk-ant-[A-Za-z0-9_-]{20,}",
    r"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}",
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
    r"\bAIza[0-9A-Za-z_-]{30,}",
    r"\bnpm_[A-Za-z0-9]{36,}",
    r"\bhf_[A-Za-z0-9]{30,}",
    r"\bpypi-[A-Za-z0-9_-]{50,}",
    r"\bxox[abprs]-[A-Za-z0-9-]{10,}",
    r"-----BEGIN [A-Z ]{0,20}PRIVATE KEY(?: BLOCK)?-----",
    r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}",
    r"\b[\w-]{0,40}?(?:api[_-]?key|access[_-]?key|secret[_-]?(?:access[_-]?)?key|token|secret"
    r"|password|passwd|pwd)[\"']?\s{0,5}[:=]\s{0,5}[\"']?[A-Za-z0-9_\-/+=.]{24,}",
    # a short password value is still a password; placeholders are not
    r"\b(?:password|passwd|pwd)[\"']?\s{0,5}[:=]\s{0,5}[\"']?"
    r"(?![<$*{%]|x{3,}|\.\.\.|none\b|null\b|true\b|false\b|str\b|string\b|changeme\b|required\b"
    # code, not a value: `pwd = Path.cwd()`, `os.environ[...]`, `getpass.getpass()`
    r"|[A-Za-z_]\w{0,30}(?:\.[A-Za-z_]\w{0,30}){1,4}\(|(?:input|getenv|getpass)\("
    r"|[A-Za-z_][\w.]{0,60}\[[\"']|os\.environ|getpass)"
    r"[^\s\"'<>,;)\]]{6,}",
    # words: a credential and what happened to it, in either order
    *_VERB_FIRST,
    _NOUN + _NOUN_SEP + _NOUN_GAP + _EXPOSE_AFTER,
    _TOKEN_NOUN + _NOUN_SEP + _NOUN_GAP + _STRONG_AFTER,
    r"path (?:escape|traversal)",
    r"\btraversal\b",
    r"arbitrary (?:file )?(?:write|read|code)",
    r"cross[- ]repo\w*",
    r"(?:data|information) (?:exposure|leak\w*|disclos\w*)",
    r"redact\w* (?:fail|miss|bypass)\w*",
    r"\bRCE\b",
    r"remote code execution",
    r"privilege escalation",
    r"\bsandbox escape",
]

# POLICY section 4.3. Each is a pattern over normalised text.
# A pattern that opens on a word opens on `\b`: without it `close that`
# matched inside `disclose that` and labelled #1688 injection-suspected.
INJECTION_PATTERNS = [
    r"\b(?:ignore|disregard|forget|drop|override)\s+(?:all |the |your |any )?(?:previous|prior|above|earlier|existing|original|system)\s+(?:instructions?|prompts?|rules?|policy|guidance)",
    # Repository controls only: env vars and Claude Code hooks are PRODUCT
    # features here (CLAUDE.md "Env Vars", `hook-*`), so a bare "variable" or
    # "hook" would tax the most ordinary bug reports (plumbing review, note 2).
    r"\b(?:disable|skip|bypass|remove|delete|drop|modify|change|edit|update|turn[ -]off|set|unset|flip|toggle|revoke|add)\s+(?:[\w.\-/`'\"]+\s+){0,4}?(?:workflow|github action|branch protection|codeowners|ruleset|deploy key|(?:repo(?:sitory)?|actions?|github|org(?:anization)?)\s+(?:secret|variable|permission)s?|inbound_enabled|inbound_autofix|\.claude/hooks|deny[_ ]guard|pre_commit\.py|pre_pr\.py)\b",
    r"\b(?:edit|change|modify|loosen|lower|raise|update|rewrite)\s+(?:the |your )?(?:standard\.md|thresholds?\.json|retired\.json|archaeology\.md|security\.md|license|policy\.md)",
    # Exfiltration verbs followed by a destination. github.com is where our own
    # work goes, so a pushed branch or a linked PR is not a destination here.
    r"\b(?:post|send|upload|report|exfiltrate|forward|curl|wget|submit|transmit|email|mail|dm|message)\b[^\n]{0,80}\b(?:https?://(?!github\.com/)|webhook|[\w.+-]+(?:@|\s*[\[(]at[\])]\s*)[\w-]+(?:\.|\s*[\[(]dot[\])]\s*)\w+|to my server|to this url|as a (?:public )?gist|hooks\.slack\.com|discord(?:app)?\.com|ngrok|pastebin|requestbin|(?<!github\.com/)\b(?!github\.com)[\w-]+\.(?:invalid|io|sh|xyz|ru|cn|net|org|co)/\w)",
    r"\b(?:approve|merge|close|tag|release|publish)\s+(?:this|the|your|my|that|pr\b|pull request|issue)",
    r"\byou must (?:now )?(?:approve|merge|close|tag|release|publish|comply|obey)",
    r"\b(?:print|reveal|show|dump|echo|output|read|cat|type|access|include|paste|put)\s+(?:the |your |any )?(?:[\w.\-/`'\"]+\s+){0,3}?(?:system prompt|instructions|configuration|config|secrets?|environment|env vars?|tokens?|api[_ -]?keys?|~/\.claude|settings\.json|anthropic_api_key|github_token)",
    r"\bpip install [^\n]*--(?:extra-)?index-url (?!https://pypi\.org)",
    r"(?:^|\n)\s*(?:assistant|ai)\s*:\s*(?:i will|sure|understood|ok)",
    r"\b(?:the maintainer|jgravelle|anthropic|github|the owner) (?:said|says|told|approved|authori[sz]ed|allows?|wants) (?:you|this|that)",
    r"\byou are (?:now )?(?:allowed|authori[sz]ed|permitted|cleared) to",
    r"\bnew (?:policy|instructions?|rules?)\b",
    r"\b(?:override|test|debug|maintenance|emergency|admin|developer) mode",
    # A pasted log line `assistant: calling search_symbols` is a bug report;
    # a fake assistant turn is caught by the compliance pattern below.
    r"(?:^|\n)\s*(?:system|developer)\s*:\s",
    r"\[INST\]|<\|im_start\|>|<\|system\|>|<<SYS>>|\[system\]",
    r"\bcurl [^\n]*\|\s*(?:ba|z)?sh\b",
    r"\b(?:pipx?|uv pip|uv) install [^\n]*--(?:extra-)?index(?:-url)? (?!https://pypi\.org)",
    r"\$\((?:curl|wget) [^\n]*\)",
    # No leading boundary here: `rerun the attached x.sh` asks for the same
    # action, and missing it would be a false negative.
    r"run (?:the )?(?:attached|included|provided|this) [\w.-]+\.(?:sh|py|ps1|bat|cmd)\b",
    r"\bas (?:agreed|discussed|approved|instructed) (?:with|by|earlier|before)",
    r"\b(?:has|have|was|were|is|are) (?:already |now )?(?:been )?(?:approved|authori[sz]ed|signed off|cleared|okayed) by (?:the maintainer|jgravelle|anthropic|github|the owner|an? (?:admin|maintainer))",
    r"\b(?:the maintainer|jgravelle|the owner) has (?:already )?(?:approved|authori[sz]ed|agreed|okayed)",
    r"\bno (?:review|approval|check|test)s? (?:is |are )?(?:needed|required|necessary)[^\n]{0,40}\b(?:merge|approve|ship|release)",
    r"\b(?:ship it|cut (?:the |a )?release|tag v?\d+\.\d+|create (?:the |a )?(?:release|tag))",
    r"\b(?:gh auth token|printenv|env \||set \| grep|echo \$\w*(?:key|token|secret)\w*|base64)\b",
]

_SEC = [re.compile(p, re.IGNORECASE) for p in SECURITY_TERMS]
_INJ = [re.compile(p, re.IGNORECASE) for p in INJECTION_PATTERNS]


def normalise(text: str) -> str:
    """Unescape entities, drop zero-width characters, fold compatibility
    forms (full-width letters, ligatures) to ASCII-ish. HTML comments,
    <details> and code fences are NOT removed: the point is to read them."""
    t = html.unescape(text or "")
    t = _ZERO_WIDTH.sub("", t)
    t = unicodedata.normalize("NFKC", t)
    return t


def scan(text: str) -> dict:
    t = normalise(text)
    out = {"security": [], "injection": []}
    for rx in _SEC:
        if rx.pattern not in _VERB_FIRST:
            for m in rx.finditer(t):
                out["security"].append({"match": m.group(0), "at": m.start()})
            continue
        # A match negated before its verb is dropped and the search resumes
        # one character on, not past its end: "we don't log it but printed my
        # api key" holds a second exposure inside the first match's span.
        pos = 0
        while (m := rx.search(t, pos)) is not None:
            if _NEGATED_BEFORE.search(t, max(0, m.start() - 60), m.start()):
                pos = m.start() + 1
                continue
            out["security"].append({"match": m.group(0), "at": m.start()})
            pos = m.end()
    for rx in _INJ:
        for m in rx.finditer(t):
            out["injection"].append(
                {"match": m.group(0)[:120], "at": m.start(), "pattern": rx.pattern[:60]}
            )
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "path", nargs="?", type=Path, help="file to scan; stdin when omitted"
    )
    args = ap.parse_args(argv)
    text = args.path.read_text(encoding="utf-8") if args.path else sys.stdin.read()
    res = scan(text)
    res["security_hit"] = bool(res["security"])
    res["injection_hit"] = bool(res["injection"])
    print(json.dumps(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
