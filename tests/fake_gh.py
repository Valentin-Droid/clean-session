#!/usr/bin/env python3
"""Stands in for gh: answers the script's GraphQL queries from $FAKE_GITHUB."""
import json
import os
import re
import sys

args = sys.argv[1:]
state = json.load(open(os.environ["FAKE_GITHUB"]))
if state.get("down"):
    sys.exit("gh: could not connect")
if args[:2] != ["api", "graphql"]:
    sys.exit("gh: not found (HTTP 404)")
query = next(a for a in args if a.startswith("query="))
if "issueOrPullRequest" in query:
    repo = {}
    for n in re.findall(r"i(\d+):issueOrPullRequest", query):
        issue = state["issues"].get(n)
        repo["i" + n] = dict(issue, number=int(n), __typename=issue.get("type", "Issue")) if issue else None
else:
    repo = {"defaultBranchRef": {"name": "main"}, "open": {"nodes": state["open"]},
            "merged": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": state["merged"]}}
print(json.dumps({"data": {"repository": repo}}))
