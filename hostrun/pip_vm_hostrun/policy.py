"""The policy file: which commands a jail may run on the host.

One rule per line, first match wins, and a command that matches nothing is refused (or asked about, if the
server was started with --ask-unknown):

    allow podman ps ...
    ask   sudo iw phy * set netns *
    deny  sudo ...

Each word is a glob (fnmatch) for the argv word in that position, so `*` never spans
words. A final `...` means "and anything after". `allow` must name at least one word.
"""
import fnmatch
import glob
import shlex
from collections import namedtuple

from .common import HostrunError

ACTIONS = ("allow", "ask", "deny")
Rule = namedtuple("Rule", "action patterns rest")


def parse(text):
    rules = []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            words = shlex.split(line)
        except ValueError as e:
            raise HostrunError(f"policy line {number}: {e}") from None
        action, patterns = words[0], words[1:]
        if action not in ACTIONS:
            raise HostrunError(f"policy line {number}: {action!r} is not allow, ask or deny")
        rest = bool(patterns) and patterns[-1] == "..."
        if rest:
            patterns = patterns[:-1]
        if action == "allow" and not patterns:
            raise HostrunError(f"policy line {number}: allow needs at least one word")
        rules.append(Rule(action, patterns, rest))
    return rules


def matches(rule, argv):
    if rule.rest:
        if len(argv) < len(rule.patterns):
            return False
    elif len(argv) != len(rule.patterns):
        return False
    return all(fnmatch.fnmatchcase(arg, pat) for arg, pat in zip(argv, rule.patterns))


def find(rules, argv):
    """The first rule that matches argv, or None."""
    for rule in rules:
        if matches(rule, argv):
            return rule
    return None


def decide(rules, argv, unknown="deny"):
    """allow, ask or deny: the first matching rule's action, else UNKNOWN."""
    rule = find(rules, argv)
    return rule.action if rule else unknown


def exact_rule(argv):
    """An `allow` line matching exactly this argv and nothing else."""
    return "allow " + " ".join(shlex.quote(glob.escape(a)) for a in argv)
