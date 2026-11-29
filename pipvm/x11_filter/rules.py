"""Allow/deny rules: glob patterns over `app/Request:detail`, newest first."""
import fnmatch
import json
import os
from pathlib import Path


def normalise(pattern):
    """`ChangeProperty:*` means `*/ChangeProperty:*`: a pattern with no app part matches any app."""
    pattern = pattern.strip()
    return pattern if "/" in pattern else "*/" + pattern


class Rules:
    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.rules = []                      # [(verdict, pattern)], newest first
        self.defaults = []                   # built in, tried after every saved rule, never saved
        if self.path and self.path.exists():
            self.rules = [(v, p) for v, p in json.loads(self.path.read_text())]

    def decide(self, subject):
        """'allow', 'deny', or None when no rule matches."""
        for verdict, pattern in [*self.rules, *self.defaults]:
            if fnmatch.fnmatchcase(subject, pattern):
                return verdict
        return None

    def add(self, verdict, pattern):
        if verdict not in ("allow", "deny"):
            raise ValueError(verdict)
        self.rules.insert(0, (verdict, normalise(pattern)))
        self.save()

    def undo(self):
        """Remove the newest rule and return it, or None."""
        if not self.rules:
            return None
        rule = self.rules.pop(0)
        self.save()
        return rule

    def save(self):
        if self.path:
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(self.rules, indent=1) + "\n")
            os.replace(tmp, self.path)

    def lines(self):
        return [f"{i + 1:3}  {verdict:5} {pattern}" for i, (verdict, pattern) in enumerate(self.rules)]
