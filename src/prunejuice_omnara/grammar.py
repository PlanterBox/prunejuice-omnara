"""Value grammar for the `omnara.*` properties and the matching command-line flags."""

from __future__ import annotations

import re

# name: (property, pattern, placeholder, flag). The flag for the Omnara project is not `--project`:
# prj core claims that name for its own scope selection.
DESTINATION = {
    "org": ("omnara.org", r"org_[a-z0-9]+", "org_...", "--org"),
    "project": ("omnara.project", r"proj_[a-z0-9]+", "proj_...", "--omnara-project"),
    "store": ("omnara.store", r"(?=.{1,64}\Z)[a-z0-9]+(?:-[a-z0-9]+)*", "<store-name>", "--store"),
}
# argparse dest of each destination flag (`project` would collide with prj's scope option)
DEST_ATTR = {"org": "org", "project": "omnara_project", "store": "store"}


def _problem(name: str, value: object) -> str | None:
    key, pattern, placeholder, _flag = DESTINATION[name]
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        return f"{key} must look like {placeholder}"
    return None


def org_problem(value: object) -> str | None:
    return _problem("org", value)


def project_problem(value: object) -> str | None:
    return _problem("project", value)


def store_problem(value: object) -> str | None:
    return _problem("store", value)
