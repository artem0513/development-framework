"""Count what a diff adds: types, exceptions, parameters, flags, conditions, endpoints, extension points.

A deterministic script, not a model. Its list goes to the independent complexity validator, which
must name an existing mechanism that could replace each new thing (a finding) or state that it
found none. Patterns are generic defaults, tunable per project under
`[change_justification]` with the `new_*` keys.
"""
import re

KINDS = ('types', 'exceptions', 'functions', 'parameters', 'flags', 'conditions', 'endpoints', 'extension_points')
DEFAULT_PATTERNS = {
    'new_types': [r'^\s*(?:export\s+)?(?:(?:public|internal|private|protected|sealed|abstract|static|partial|data)\s+)*'
                  r'(?:class|record|interface|enum|struct|type)\s+\w+'],
    'new_flags': [r'\b(?:is|has|show|can|should|hide|enable|allow)[A-Z_]\w*\s*[:=]',
                  r'["\'](?:is|has|show|can|should|hide|enable|allow)_\w+["\']\s*:', r'\bbool\s+\w+\s*[;=,)]'],
    'new_conditions': [r'^\s*(?:if|elif|else\s+if|switch|case|when|unless)\b', r'\?\s*[^:?]+\s*:', r'&&|\|\|',
                       r'^\s*(?:except|catch)\b'],
    'new_endpoints': [r'\[\s*Http(?:Get|Post|Put|Patch|Delete)\b', r'\bMap(?:Get|Post|Put|Patch|Delete)\s*\(',
                      r'@(?:app|router|bp|api)\.(?:get|post|put|patch|delete|route)\b', r'\brouter\.(?:get|post|put|patch|delete)\s*\('],
    'new_extension_points': [r'\b(?:abstract|virtual)\s+\w', r'\b(?:register|subscribe|add_handler|AddScoped|AddSingleton|AddTransient)\w*\s*[(<]',
                             r'\bon[A-Z]\w*\s*[:=]\s*(?:\(|function|async)'],
}
KIND_KEYS = {'types': 'new_types', 'flags': 'new_flags', 'conditions': 'new_conditions', 'endpoints': 'new_endpoints',
             'extension_points': 'new_extension_points'}
MAX_ITEMS = 200
MAX_LINE_CHARACTERS = 200
NOT_PRODUCTION = re.compile(r'\.(?:md|markdown|rst|adoc|txt)$|(?:^|/)conftest\.py$|(?:^|/)[\w.]*\.Tests?/', re.I)


def _net_added(hunk):
    """Added lines whose text the hunk did not also remove: a moved or re-indented line is not new."""
    removed = {line.strip() for line in hunk['removed']}
    return [line for line in hunk['added'] if line.strip() and line.strip() not in removed]


def count(hunks, patterns):
    """[{hunk, kind, line}] for each new thing, plus totals per kind."""
    from ..ci_check import TEST_PATH
    from .hunks import _definitions
    items = []
    gone = {}
    for hunk in hunks:
        for name, lines in ({} if hunk.get('opaque') else _definitions(patterns['definitions'], hunk['removed'])).items():
            gone.setdefault(name, set()).update(lines)
    for hunk in hunks:
        if hunk.get('opaque'):
            continue
        added = _net_added(hunk)
        for kind, key in KIND_KEYS.items():
            for line in added:
                if any(re.search(pattern, line) for pattern in patterns[key]):
                    items.append({'hunk': hunk['id'], 'kind': kind, 'line': line.strip()[:MAX_LINE_CHARACTERS]})
        for line in added:
            if any(re.search(pattern, line) for pattern in patterns['error_types']):
                items.append({'hunk': hunk['id'], 'kind': 'exceptions', 'line': line.strip()[:MAX_LINE_CHARACTERS]})
        before = _definitions(patterns['definitions'], hunk['removed'])
        for name, lines in _definitions(patterns['definitions'], hunk['added']).items():
            if name in before and before[name] != lines:
                items.append({'hunk': hunk['id'], 'kind': 'parameters', 'line': sorted(lines)[0][:MAX_LINE_CHARACTERS]})
            elif lines - gone.get(name, set()) and not NOT_PRODUCTION.search(hunk.get('path', '')) \
                    and not TEST_PATH.search(hunk.get('path', '')):
                items.append({'hunk': hunk['id'], 'kind': 'parameters' if name in gone and name not in before else 'functions',
                              'line': sorted(lines - gone.get(name, set()))[0][:MAX_LINE_CHARACTERS]})
        for line in added:
            if any(re.search(pattern, line) for pattern in patterns['signatures']):
                items.append({'hunk': hunk['id'], 'kind': 'parameters', 'line': line.strip()[:MAX_LINE_CHARACTERS]})
    totals = {kind: sum(1 for item in items if item['kind'] == kind) for kind in KINDS}
    return items[:MAX_ITEMS], totals


def cut(things, totals):
    total = sum(totals.values())
    return (f'Only the first {len(things)} of {total} new things are listed and searched for in the existing code.'
            if len(things) < total else None)
