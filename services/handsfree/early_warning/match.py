"""
Find the issues in the database that look like a new one.

Rules only, no AI: this step reads thousands of issues and has to be quick and
repeatable. It scores how alike two issues are in fail symptom, test scenario,
platform, Wi-Fi card and wording, and returns a short list. judge.py then
reads that short list and decides which ones are really alike.
"""

from __future__ import annotations

import math
import re
import threading
from collections import Counter
from typing import Optional

# Share of each part in the 0..1 score. Tuned on pairs of issues that
# engineers had linked as duplicates.
WEIGHTS = {"text": 0.70, "symptom": 0.14, "scenario": 0.06, "platform": 0.05, "card": 0.05}
OTHER_RADIO = 0.6         # a Wi-Fi issue against a Bluetooth one: score x this
SUBJECT_WEIGHT = 3.0      # a word of the title counts this many times

_WORD_RE = re.compile(r"[a-z][a-z0-9+]{1,}|\d{4,5}\b|0x[0-9a-f]{2,8}|[\u4e00-\u9fff]+", re.I)
_TAG_RE = re.compile(r"\[[^\[\]]{1,60}\]")
_STOP = set("""the a an and or of to in on at is are was were be been it its this that these those with without for from
by as not no can will would could should may we you your our they he she i have has had do does did please help hi hello
dear thanks thank regards issue issues problem case customer intel test tested testing found find after before when while
during then than also if but so into out up one two all any some more most other same check steps step result results
expected actual reproduce repro rate fail failed failure units unit times time version driver drivers windows win win11
system information info bios os platform configuration log logs attached attachment see below above need needs using use
used wifi wi fi wlan bluetooth bt wireless nic module""".split())
_STEM_RE = re.compile(r"(?:ing|ed|es|s)$")


def _words(text: str) -> list[str]:
    out = []
    for w in _WORD_RE.findall((text or "").lower()):
        if "\u4e00" <= w[0] <= "\u9fff":
            out += [w[i:i + 2] for i in range(len(w) - 1)] or [w]       # Chinese: pairs of characters
        elif w not in _STOP:
            out.append(_STEM_RE.sub("", w) if len(w) > 5 else w)
    return out


def _terms(issue: dict) -> Counter:
    """Words and word pairs. The [Customer][Project][PTL][BE211] tags of a
    title are left out: they say whose issue it is, not what fails, and the
    platform and the card are scored on their own."""
    counts: Counter = Counter()
    title = _words(_TAG_RE.sub(" ", issue["subject"]) or issue["subject"])
    if len(title) < 2:
        title = _words(issue["subject"])
    for words, weight in ((title, SUBJECT_WEIGHT), (_words(issue["steps"])[:150], 1.0),
                          (_words(issue["description"])[:300], 1.0)):
        for w in words:
            counts[w] += weight
        for a, b in zip(words, words[1:]):
            counts[f"{a} {b}"] += weight
    return counts


def _first_word(name: str) -> str:
    m = re.match(r"\W*([^\W_]+)", name or "")
    return m.group(1).casefold() if m else ""


def _title_words(subject: str) -> list[str]:
    """Words of the leading [tags] of a title, where the customer is named."""
    return [w.casefold() for tag in _TAG_RE.findall(subject)[:3] for w in re.findall(r"[^\W_]+", tag)]


class Index:
    def __init__(self, issues: list[dict]):
        self.issues = {i["key"]: i for i in issues}
        # Customer names as the forms spell them, learned from the issues
        # that have one: {first word: name}.
        names = Counter(i["customer"] for i in issues if i["customer"])
        self._makers: dict[str, str] = {}
        for name, _n in names.most_common():
            self._makers.setdefault(_first_word(name), name)
        terms = {k: _terms(i) for k, i in self.issues.items()}
        df: Counter = Counter()
        for t in terms.values():
            df.update(t.keys())
        n = max(1, len(terms))
        self._idf = {t: math.log(1 + n / c) for t, c in df.items()}
        self._rare = math.log(1 + n)
        self._tag_idf = {}
        for field in ("symptoms", "scenarios"):
            c = Counter(tag for i in self.issues.values() for tag in i[field])
            self._tag_idf[field] = {tag: math.log(1 + n / v) for tag, v in c.items()}
        self._postings: dict[str, list] = {}
        for key, t in terms.items():
            for term, w in self._vector(t).items():
                # Also words only one issue has: the case being compared may
                # not be in the index, and a crash signature is such a word.
                self._postings.setdefault(term, []).append((key, w))
        # A case and the bug filed for it are one issue.
        self._links: dict[str, set] = {}
        for k, i in self.issues.items():
            if i["linked_key"]:
                self._links.setdefault(k, set()).add(i["linked_key"])
                self._links.setdefault(i["linked_key"], set()).add(k)

    def _vector(self, terms: Counter) -> dict[str, float]:
        v = {t: (1 + math.log(c)) * self._idf.get(t, self._rare) for t, c in terms.items()}
        norm = math.sqrt(sum(w * w for w in v.values())) or 1.0
        return {t: w / norm for t, w in v.items()}

    def customer(self, issue: dict) -> str:
        """Whose issue it is: the OEM of the form, else a known customer named
        in the title's tags, else the account ("ACMECOMP INC." is "Acme" when
        a form spells it that way)."""
        if issue["customer"]:
            return issue["customer"]
        for word in _title_words(issue["subject"]):
            if word in self._makers:
                return self._makers[word]
        account = _first_word(issue["account"])
        for word, name in self._makers.items():
            if account and (account == word or (len(word) >= 4 and account.startswith(word))):
                return name
        return issue["account"]

    def knows_customer(self, name: str) -> bool:
        """A name some form gives as the OEM, not only an account."""
        return _first_word(name) in self._makers

    def same_customer(self, issue: dict, other: dict) -> Optional[bool]:
        """None when it is not known. "Different" is what the warning is
        about, so it is only said when nothing speaks against it: an account
        may be the factory that builds the other customer's laptop."""
        a, b = self.customer(issue), self.customer(other)
        if not a or not b:
            return None
        wa, wb = _first_word(a), _first_word(b)
        if wa == wb or wa in _title_words(other["subject"]) or wb in _title_words(issue["subject"]):
            return True
        return False

    def family(self, issue: dict) -> set:
        """The issue itself, the bug filed for it, and other cases on that bug."""
        seen, todo = set(), {issue["key"], issue["linked_key"]} - {""}
        while todo:
            k = todo.pop()
            seen.add(k)
            todo |= self._links.get(k, set()) - seen
        return seen

    def _tag_score(self, field: str, a: list, b: list) -> float:
        """Weighted overlap: sharing "wake on LAN" says more than sharing
        "driver install / update"."""
        if not a or not b:
            return 0.0
        idf = self._tag_idf[field]
        w = lambda tags: sum(idf.get(t, self._rare) for t in tags)
        return w(set(a) & set(b)) / min(w(set(a)), w(set(b)))

    def search(self, issue: dict, limit: int = 10, before: str = "") -> list[dict]:
        """The most similar issues, best first:
        {issue, score, parts, also: [other keys of the same issue]}.
        before: only issues created earlier (for measuring on history)."""
        text: Counter = Counter()
        for term, w in self._vector(_terms(issue)).items():
            for key, v in self._postings.get(term, ()):
                text[key] += w * v
        own = self.family(issue)
        named = set(issue.get("refs") or ())
        found = []
        for key, other in self.issues.items():
            if key in own or (before and other["created"] >= before):
                continue
            cited = key in named or issue["key"] in other["refs"]
            parts = {
                "text": min(1.0, text[key] * 2.2),      # 0.45 and up is nearly the same text
                "symptom": self._tag_score("symptoms", issue["symptoms"], other["symptoms"]),
                "scenario": self._tag_score("scenarios", issue["scenarios"], other["scenarios"]),
                "platform": float(bool(set(issue["platforms"]) & set(other["platforms"]))),
                "card": float(bool(set(issue["cards"]) & set(other["cards"]))),
            }
            if not cited and not text[key]:
                continue
            score = sum(WEIGHTS[p] * v for p, v in parts.items())
            if {issue["radio"], other["radio"]} == {"wifi", "bt"}:
                score *= OTHER_RADIO
            found.append({"issue": other, "score": round(1.0 if cited else score, 3),
                          "parts": {p: round(v, 2) for p, v in parts.items()}, "cited": cited})
        found.sort(key=lambda m: (-m["score"], m["issue"]["key"]))
        # One entry per issue: a case and its bug are shown together, under
        # the one that scored best.
        out, covered = [], {}
        for m in found:
            key = m["issue"]["key"]
            if key in covered:
                covered[key]["also"].append(key)
                continue
            if len(out) >= limit:
                break
            m["also"] = []
            out.append(m)
            for k in self.family(m["issue"]):
                covered[k] = m
        return out


_cache: dict = {}
_cache_lock = threading.Lock()


def index_for(db) -> Index:
    """The index of a database, rebuilt only when its issues changed."""
    with _cache_lock:
        version = (str(db.path),) + db.version()
        if _cache.get("version") != version:
            _cache.update(version=version, index=Index(db.all_issues()))
        return _cache["index"]


def compare(issue: dict, other: dict) -> dict:
    """Platform and card, side by side: same | different | unknown."""
    def field(name: str) -> dict:
        a, b = issue[name], other[name]
        same = sorted(set(a) & set(b))
        state = "unknown" if not a or not b else "same" if same else "different"
        return {"state": state, "new": a, "known": b, "shared": same}
    return {"platform": field("platforms"), "card": field("cards")}

