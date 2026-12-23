#!/usr/bin/env python3
"""Check public files and filenames without printing any matching content."""
import hashlib
import os
from pathlib import Path
import re
import unittest

HERE = Path(__file__).resolve()
ROOT = HERE.parents[1]

# SHA-256 of each private literal in lowercase, grouped by byte length. The
# repository can reject these names and identifiers without publishing them.
DENIED = {
    4: {
        "c98e85f249002f03068e2a61e1a1df5c0db035d6cdf41d00ff6056ed63060947",
    },
    5: {
        "77e936e2e5b25a66b67eab2b5741bc51d82a355f51b61029b7a8957bba7228de",
        "cdcd0237cd5998c6f00513c1e9d41fed4d975040b7e65aad049b8dbf549f28c3",
    },
    6: {
        "3ef17c290e9d1415d413cf68a15ad3fe221277824a19a68c4eabd7ce4aee0bcc",
        "684563ffd56642d7428fb9be2fe489b96ec83aa1b737b29cd7d31ac1b3d9fd26",
        "9f79fd6cdc880e3914ac75b50d71222d29d4e5e8680bc14e18e5ef28c1981484",
    },
    7: {
        "9fd09dc33545f9cc19b81ebd0b98c4fd8c66ed1e34de89f4c9a81e6b26dc0d54",
    },
    9: {
        "6ad0c3810d73a87782d70f2a8b6e5983b595cd1611bd4cd7f7e656b5c1626c77",
        "8005e99ddb6dd60659ff2944e472a15ddbc0db43699bfb52ec590ea55b27eba3",
        "919d3f48b1bfb696bad8147e8819a8f67569af7c9ab4aae9e0b4f71e3ea500e3",
        "f77fdf21c403eb0fa87b14189867ba60a3228eff80b5bda092927eef807fbbca",
    },
    10: {
        "a3d7e1f4b102b73a740d91601b7c82d0bdf8af5500d2c93b8e7403dae44f3ecb",
    },
    11: {
        "0f0f0e5caddcdc9cf637619927f648f45eb3dd9a5829fc3fc7100a5373e3b857",
        "30cfe01d67667aa9a5cec8bb0744784619f34420ee350bbe83aac48dc8267671",
    },
}
PATTERNS = {
    "email address": re.compile(rb"[\w.!#$%&'*+/=?^{}|~-]+@[\w.-]+\.[a-z]{2,}", re.I),
    "private key": re.compile(rb"BEGIN\s+(?:[A-Z0-9]+ )*PRIVATE\s+KEY", re.I),
    "team identifier": re.compile(rb"\b(?=[A-Z0-9]{10}\b)(?=[A-Z0-9]*[A-Z])(?=[A-Z0-9]*[0-9])[A-Z0-9]+\b"),
    "credential": re.compile(rb"(?:gh[pousr]_[a-zA-Z0-9]{30,}|github_pat_[a-zA-Z0-9_]{30,}|sk-[\w-]{32,})"),
}


def findings(data):
    for label, pattern in PATTERNS.items():
        if pattern.search(data):
            yield label
    # Include matches inside a longer identifier, bundle ID, URL or path.
    for word in re.findall(rb"[a-z0-9.]{4,}", data.lower()):
        for length, digests in DENIED.items():
            for i in range(len(word) - length + 1):
                if hashlib.sha256(word[i:i + length]).hexdigest() in digests:
                    yield "private project name, identifier or endpoint"
                    return


def repository_files():
    for directory, subdirs, names in os.walk(ROOT):
        if ".git" in subdirs:
            subdirs.remove(".git")
        for name in subdirs + names:
            path = Path(directory, name)
            if name == ".git" or path == HERE:
                continue
            if path.is_symlink():
                yield path, os.fsencode(os.readlink(path))
            elif path.is_file():
                yield path, path.read_bytes()


class PublicHygieneTests(unittest.TestCase):
    def test_repository(self):
        problems = []
        for path, content in repository_files():
            relative = os.fsencode(path.relative_to(ROOT))
            if any(findings(relative)):
                problems.append("A filename contains private information")
                continue
            for category in findings(content):
                problems.append(f"{path.relative_to(ROOT)} contains a {category}")
        self.assertFalse(problems, "\n".join(problems))


if __name__ == "__main__":
    unittest.main()
