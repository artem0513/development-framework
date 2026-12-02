"""Diff hunks with stable ids and heuristic detection of protected change categories.

The engine is language-agnostic: categories are found by line patterns and path globs that a
project can tune in `.devframework/config.toml` under `[change_justification]`. Detection only
decides which hunks need an owner approval in the change ledger, which add a file, a registration or a
global handler (each needs an implements chain), which introduce a value (each needs a search record) and which
repeat a new value in several files; it never approves anything.
A false positive is resolved by an approval or by tuning the project patterns, never by a skip.
"""
import difflib
import fnmatch
import hashlib
import re
import tomllib
from pathlib import Path

# Lines of unchanged context that join two edits into one hunk, as `git diff` does.
HUNK_CONTEXT_LINES = 3
# A hunk id is the path plus this many hex digits of the hash of its removed and added lines.
HUNK_ID_DIGITS = 12
# Moved-line detection ignores short lines such as "}", "return" or "end".
MOVED_LINE_MIN_CHARACTERS = 8
# A removed and an added line this similar are one statement rewritten in place or moved (1.0: exact moves only).
SIMILAR_LINE_RATIO = 0.6
# Above this many removed x added line pairs in one file, only exact moves are compared (generated or lock files).
SIMILARITY_PAIR_LIMIT = 200000
CONFIG_SECTION = 'change_justification'
CONFIG_LIMIT_BYTES = 65536

# The categories every intent contract keeps unchanged unless a requirement names them.
CATEGORIES = {
    'access': 'access, roles and authorization',
    'visibility': 'visibility: who sees which UI, data or tabs',
    'order': 'order of existing checks and statements',
    'messages': 'existing user-visible messages and status codes',
    'signatures': 'public signatures, parameters and API contracts',
    'shared_files': 'shared or global files: base classes, root components, shared guards, infrastructure',
}

# A number a codebase would name: not -1, 0 or 1, optionally a product or sum of numbers (50 * 1024).
VALUE_NUMBER = r'(?!-?[01](?![\d.]))-?\d[\d_]*(?:\.\d+)?(?:\s*[-+*/]\s*\d[\d_]*(?:\.\d+)?)*'
MODIFIERS = r'(?:(?:export|public|private|protected|internal|static|readonly|final|const|let|var|val)\s+)*'
# A type annotation (number | null, Optional[int]); no spaces inside a name, so a run of spaces has one reading.
TYPE = r'[\w<>\[\]?.]+(?:\s*\|\s*[\w<>\[\]?.]+)*'
# A statement that sets a field or property to a value, (target, value): not a local declaration (var, const, a
# type), an argument or an entry (a trailing comma), which read a value rather than hold a default.
ASSIGNED = re.compile(r'^\s*(?:@\w+(?:\([^)]*\))?\s+)*(?:(?:public|private|protected|internal|readonly|static|override)\s+)*'
                      r'(?:this\.|self\.)?([A-Za-z_][\w.]*)\s*(?::\s*' + TYPE + r'\s*)?=(?![=>])\s*(' + VALUE_NUMBER
                      + r'|[A-Za-z_][\w.]*)\s*(?:;\s*)?$')
# A template or JSX property bound to a name: [maxSizeKb]="LIMIT" or maxSizeKb={LIMIT}, (target, value) pairs; only
# in markup files, since code strings use the same braces (f"max={LIMIT}").
BOUND = re.compile(r'\[([A-Za-z_][\w.]*)\]\s*=\s*"\s*([A-Za-z_][\w.]*)\s*"|\b([A-Za-z_]\w*)\s*=\s*\{\s*([A-Za-z_][\w.]*)\s*\}')
MARKUP_FILE = re.compile(r'\.(?:html?|tsx|jsx|vue|svelte|cshtml|razor)$', re.IGNORECASE)
# Tests, generated migrations, documentation and style sheets hold literals by nature; they introduce no value
# of the code base.
VALUE_EXEMPT = re.compile(r'(?:^|/)[Mm]igrations/|\.(?:md|rst|txt|css|scss|sass|less|svg|lock)$')
# Configuration files per environment repeat a key by design; repeated consumer assignments are a code concern.
CONFIGURATION_FILE = re.compile(r'\.(?:json|ya?ml|toml|ini|config|env|xml|properties)$', re.IGNORECASE)

# Defaults for C#, TypeScript/Angular and Python-style code; a project replaces any list in its config.
DEFAULT_PATTERNS = {
    'access': [r'\[\s*(Authorize|AllowAnonymous)\b', r'\bRequireAuthorization\s*\(', r'\bRoles\s*[=.]',
               r'\bIsInRole\s*\(', r'\bForbid\s*\(', r'\b(Forbidden|Unauthorized)\w*\(',
               r'\bcanActivate\b', r'@PreAuthorize\b', r'\bpermission_required\b', r'\bpolicy\s*[:=]'],
    # Role predicates count when an existing use changes or a new use decides something (a condition),
    # not when a new value is merely computed from them (a can_edit flag).
    'access_predicates': [r'\bis_?(admin|manager|member|owner)\b', r'\b[Ii]s(Admin|Manager|Member|Owner)\b',
                          r'\b[Hh]as_?(Role|Permission|Access)\s*\('],
    'conditions': [r'^\s*(if|elif|else if|while|unless|when)\b', r'^\s*(return\s+)?(not\s+|!)?[\w.]+\s*\([^)]*\)\s*;?\s*$',
                   r'[?]\s*[^:]+:', r'=>'],
    'visibility': [r'\*ngIf\b', r'@if\s*\(', r'\bv-(if|show)\b', r'\[hidden\]', r'\{#if\b', r'\bng-show\b',
                   r'\b[Ss]how_?\w*\s*[:=]', r'\b(is)?[Vv]isible\w*\s*[:=]', r'display\s*:\s*none'],
    'signatures': [r'@Input\s*\(', r'@Output\s*\(', r'\[From(Query|Route|Body|Header|Form)\]', r'@(Query|Param|Body)\s*\('],
    'definitions': [r'^\s*(?:async\s+)?def\s+(\w+)\s*\((.*)', r'^\s*(?:export\s+)?(?:async\s+)?function\s+(\w+)\s*\((.*)',
                    r'^\s*(?:public|private|protected|internal)\b[^=;(]*?\b(\w+)\s*\((.*)',
                    r'^\s*(?:public\s+|private\s+|protected\s+)?(?:async\s+)?(\w+)\s*\(([^)]*\)?)\s*(?::\s*[\w<>\[\]|. ]+)?\s*\{'],
    'error_types': [r'\b(?:class|record|interface)\s+\w*(?:Exception|Error)\b', r'\bextends\s+\w*(?:Exception|Error)\b'],
    'messages': [r'"[^"\n]*[A-Za-z][^"\n]*\s[^"\n]*"', r"'[^'\n]*[A-Za-z][^'\n]*\s[^'\n]*'"],
    'statuses': [r'\b(?:StatusCode|status_code|status|Status)\w*\s*[:=(]\s*[1-5]\d\d\b', r'\breturn\s+[1-5]\d\d\b'],
    # Ignored dependency folders of the task repository that ablation links into its copy instead of copying.
    'ablation_links': ['node_modules', '.venv', 'venv'],
    'shared_files': ['*ControllerBase*', '*BaseController*', '*controller_base*', '*base_controller*', '*/shared/*',
                     '*.guard.ts', '*/guards/*', '*/middleware/*', '*/Middleware/*', '*app.component.*', '*app.module.*',
                     '*app.config.*', '*app.routes.*'],
    # Added lines that register something for the whole application: services, middleware, filters, providers.
    'registrations': [r'\b[Ss]ervices\s*\.\s*Add\w*\s*[<(]', r'\.\s*Add(?:Scoped|Singleton|Transient|HostedService|DbContext)\w*\s*[<(]',
                      r'\bapp\s*\.\s*[Uu]se\w*\s*[<(]', r'\.\s*Filters\s*\.\s*Add\w*\s*[<(]', r'\bbuilder\s*\.\s*Register\w*\s*[<(]',
                      r'\bprovide[A-Z]\w*\s*\(', r'\{\s*provide\s*:', r'\.(?:register_blueprint|add_middleware|include_router)\s*\(',
                      r'\badmin\s*\.\s*site\s*\.\s*register\s*\(', r'^\s*(?:MIDDLEWARE|INSTALLED_APPS)\s*\+?=', r'@receiver\s*\(',
                      r'@Bean\b', r'\badd(?:Interceptors|Filters)\s*\('],
    # Added lines that define or switch on a handler every request, query or error passes through.
    'global_handlers': [r'\bI(?:Async)?(?:Action|Authorization|Exception|Resource|Result|Page)Filter\b',
                        r'\b(?:Action|Exception|Result)FilterAttribute\b', r'\bI(?:Middleware|ExceptionHandler|StartupFilter)\b',
                        r'\bHasQueryFilter\s*\(', r'\bHttpInterceptor(?:Fn)?\b', r'\bwithInterceptors\s*\(',
                        r'\bimplements\s+(?:ErrorHandler|Filter|HandlerInterceptor)\b', r'\bextends\s+OncePerRequestFilter\b',
                        r'@(?:Rest)?ControllerAdvice\b', r'@\w+\s*\.\s*(?:errorhandler|before_request|after_request|before_app_request|'
                        r'exception_handler|middleware)\b', r'^\s*sys\s*\.\s*excepthook\s*=', r'\bclass\s+\w*Middleware\b'],
    # Added lines that introduce a value a codebase keeps at one source (configuration, an options class, a shared
    # default): a named constant, or a setting, property or field bound to a number. Group 1 names the value.
    'new_values': [r'^\s*' + MODIFIERS + r'(?:[\w<>\[\]?.]+\s+)?([A-Z][A-Z0-9_]{2,})\s*(?::[^=]+)?=(?![=>])',
                   r'\b(?:const|static\s+readonly|static\s+final)\s+[\w<>\[\]?.]+\s+([A-Za-z_]\w*)\s*=(?![=>])',
                   r'^\s*export\s+const\s+([A-Za-z_]\w*)\s*(?::[^=]+)?=\s*(?:["\'`{\[]|-?\d)',
                   r'^\s*(?:@\w+(?:\([^)]*\))?\s+)*' + MODIFIERS + r'(?:[\w<>\[\]?.]+\s+)?["\']?([A-Za-z_][\w.\-]*)["\']?\s*'
                   r'(?:\{[^}]*\}\s*)?(?::\s*' + TYPE + r'\s*)?[:=](?![=>])\s*["\']?' + VALUE_NUMBER + r'["\']?\s*'
                   r'(?:[;,)}]+\s*)?(?:(?://|#).*)?$'],
}
# What a hunk adds to the structure of the code base; without an implements chain it is flagged at the gate.
STRUCTURAL = ('new_file', 'registration', 'global_handler')
# Keywords that a definition pattern may capture as a name but that never name a function.
NOT_NAMES = {'if', 'for', 'while', 'switch', 'catch', 'return', 'using', 'lock', 'foreach', 'with', 'elif', 'new'}


def load_patterns(project_root):
    """Default patterns, each list replaced by the project's `[change_justification]` list when present."""
    from .complexity import DEFAULT_PATTERNS as COMPLEXITY_PATTERNS
    patterns = {key: list(value) for key, value in {**DEFAULT_PATTERNS, **COMPLEXITY_PATTERNS}.items()}
    patterns['similar_line_ratio'] = SIMILAR_LINE_RATIO
    path = Path(project_root) / '.devframework' / 'config.toml'
    if not path.is_file() or path.stat().st_size > CONFIG_LIMIT_BYTES:
        return patterns
    try:
        section = tomllib.loads(path.read_text(encoding='utf-8')).get(CONFIG_SECTION) or {}
    except (UnicodeError, tomllib.TOMLDecodeError) as error:
        raise ValueError('Invalid .devframework/config.toml: ' + str(error)) from error
    for key, value in section.items():
        if key == 'similar_line_ratio':
            if type(value) not in (int, float) or not 0.5 <= value <= 1:
                raise ValueError('change_justification.similar_line_ratio must be a number from 0.5 to 1')
            patterns[key] = float(value)
            continue
        if key not in patterns or not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError('change_justification.' + key + ' must be one of ' + ', '.join(sorted(patterns))
                             + ' and a list of strings')
        if key not in ('shared_files', 'ablation_links'):
            for item in value:
                re.compile(item)
        patterns[key] = list(value)
    return patterns


def hunk_id(path, removed, added):
    digest = hashlib.sha256('\n'.join([path, *('-' + line for line in removed), *('+' + line for line in added)])
                            .encode('utf-8')).hexdigest()
    return path + '#' + digest[:HUNK_ID_DIGITS]


def opaque_hunk(path, before_hash, after_hash, patterns):
    """One hunk for a file whose lines cannot be compared (binary, non-UTF-8, mode or line endings only)."""
    digest = hashlib.sha256('\n'.join([path, str(before_hash), str(after_hash)]).encode('utf-8')).hexdigest()
    shared = any(fnmatch.fnmatchcase(path, glob) or fnmatch.fnmatchcase('/' + path, glob) for glob in patterns['shared_files'])
    return {'id': path + '#' + digest[:HUNK_ID_DIGITS], 'path': path, 'header': '@@ whole file, not compared by line @@',
            'removed': [], 'added': [], 'opcodes': [], 'opaque': True, 'formatting_only': False,
            'categories': ['shared_files'] if shared else [], 'structural': ['new_file'] if before_hash is None else []}


def file_hunks(path, before, after):
    """Hunks of one file: ids, header, removed and added lines, joined like `git diff` context."""
    old, new = (before or '').splitlines(), (after or '').splitlines()
    hunks, seen = [], {}
    for group in difflib.SequenceMatcher(None, old, new, autojunk=False).get_grouped_opcodes(HUNK_CONTEXT_LINES):
        removed = [line for tag, i1, i2, _, _ in group if tag != 'equal' for line in old[i1:i2]]
        added = [line for tag, _, _, j1, j2 in group if tag != 'equal' for line in new[j1:j2]]
        first, last = group[0], group[-1]
        header = '@@ -%d,%d +%d,%d @@' % (first[1] + 1, last[2] - first[1], first[3] + 1, last[4] - first[3])
        base = hunk_id(path, removed, added)
        seen[base] = seen.get(base, 0) + 1
        # The same edit twice in one file (a guard in two endpoints) stays two hunks with two reasons.
        hunks.append({'id': base if seen[base] == 1 else base + '.' + str(seen[base]), 'path': path, 'header': header,
                      'removed': removed, 'added': added, 'opcodes': [list(row) for row in group]})
    return hunks


def _matches(patterns, lines):
    return any(re.search(pattern, line) for pattern in patterns for line in lines)


def _definitions(patterns, lines):
    found = {}
    for line in lines:
        for pattern in patterns:
            match = re.search(pattern, line)
            if match and match.group(1) not in NOT_NAMES:
                found.setdefault(match.group(1), set()).add(line.strip())
                break
    return found


def _literals(patterns, lines):
    return {match.group(0) for pattern in patterns for line in lines for match in re.finditer(pattern, line)}


def _value_exempt(path):
    from ..ci_check import TEST_PATH
    return bool(TEST_PATH.search(path) or VALUE_EXEMPT.search(path))


def _value_name(patterns, line):
    """The name of the value a line introduces (a constant, setting or field), or None."""
    for pattern in patterns:
        match = re.search(pattern, line)
        if match:
            return match.group(1) if match.groups() else match.group(0).strip()
    return None


def _shape(line):
    """A line with its numbers masked: an existing setting given another number keeps its shape."""
    return re.sub(r'\d[\d_.]*', '#', ' '.join(line.split()))


def _duplicated(hunks):
    """Mark hunks that set one property to the same new value in two or more code files: consumers of a shared
    component or helper repeating a default the shared one could hold once."""
    names = {name for hunk in hunks for name in hunk.get('new_values', [])}
    found = {}
    for hunk in hunks:
        hunk['duplicated_values'] = []
        if hunk.get('opaque') or _value_exempt(hunk['path']) or CONFIGURATION_FILE.search(hunk['path']):
            continue
        kept = {line.strip() for line in hunk['removed']}
        for line in hunk['added']:
            if line.strip() in kept:
                continue
            match = ASSIGNED.match(line)
            pairs = [(match.group(1), match.group(2))] if match else []
            if MARKUP_FILE.search(hunk['path']):
                pairs += [(bound[0] or bound[2], bound[1] or bound[3]) for bound in BOUND.findall(line)]
            for target, value in pairs:
                value = ''.join(value.split())
                parts = value.split('.')
                # A new value by its name (bare or on a type; a member of an instance is a channel read), or a number
                # set on another object's member (each consumer configuring a shared one).
                if re.fullmatch(VALUE_NUMBER, value) is not None:
                    if '.' not in target:  # only a statement sets a number; a template binds names here
                        continue
                elif not (parts[-1] in names and (len(parts) == 1 or parts[-2][:1].isupper())):
                    continue
                found.setdefault((target.split('.')[-1], value), {}).setdefault(hunk['path'], []).append(hunk)
    for (target, value), paths in found.items():
        if len(paths) > 1:
            note = f'{target} = {value} in {len(paths)} files'
            for members in paths.values():
                for hunk in members:
                    if note not in hunk['duplicated_values']:
                        hunk['duplicated_values'].append(note)
    return hunks


def _layout(lines):
    """Lines with their indentation kept (it can carry meaning) and other whitespace collapsed."""
    return [line[:len(line) - len(line.lstrip())] + ' '.join(line.split()) for line in lines if line.strip()]


def _meaningful(line):
    text = line.strip()
    return len(text) >= MOVED_LINE_MIN_CHARACTERS and re.search(r'\w', text) is not None


def _reordered(hunks, old, new, ratio=SIMILAR_LINE_RATIO, definitions=()):
    """Ids of hunks holding a statement that now sits on the other side of an unchanged line.

    A removed line is paired with its most similar added line; when an unchanged line lies before
    one and after the other, the statement moved across it, even if its text was also rewritten.
    """
    if old is None:
        return set()
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    anchors = [(block.a + k, block.b + k) for block in matcher.get_matching_blocks() for k in range(block.size)
               if _meaningful(old[block.a + k])]
    removed = {i: hunk['id'] for hunk in hunks for tag, i1, i2, _, _ in hunk['opcodes'] if tag != 'equal' for i in range(i1, i2)}
    added = {j: hunk['id'] for hunk in hunks for tag, _, _, j1, j2 in hunk['opcodes'] if tag != 'equal' for j in range(j1, j2)}
    inside_new = _new_definition_lines(old, new, definitions)
    # An unchanged line inside an extracted helper now runs where its own function calls that helper.
    def placed(i, j):
        return _call_site(new, inside_new[j], inside_new, _span(new, _enclosing(old, i, definitions), definitions))
    anchors = [(ai, bj if bj not in inside_new else placed(ai, bj)) for ai, bj in anchors]
    anchors = [(ai, bj) for ai, bj in anchors if bj is not None]
    found = set()
    exact_only = ratio >= 1 or len(removed) * len(added) > SIMILARITY_PAIR_LIMIT
    exact = {}
    for j in added:
        exact.setdefault(new[j].strip(), j)
    for i, owner in removed.items():
        if not _meaningful(old[i]):
            continue
        best = exact.get(old[i].strip())
        if best in inside_new:
            # Moved into an extracted helper: it now runs where its own function calls the helper.
            best = placed(i, best)
        if best is None and not exact_only:
            # A rewritten statement is only paired inside its own hunk; across hunks only exact moves count.
            threshold = ratio
            for j in (j for j, hunk_id in added.items() if hunk_id == owner and j not in inside_new):
                score = difflib.SequenceMatcher(None, old[i].strip(), new[j].strip()).ratio()
                if score >= threshold:
                    best, threshold = j, score
        if best is not None and any((ai > i) != (bj > best) for ai, bj in anchors):
            found.update({owner, added.get(best, owner)})
    return found


def _indent(line):
    return len(line) - len(line.lstrip())


def _new_definition_lines(old, new, definitions):
    """{line index: definition name} for the lines of each definition new to the file (an extracted helper).

    A definition spans its header and the following lines indented deeper (blank lines included), plus a
    closing brace at its own indentation.
    """
    old_names = set(_definitions(definitions, old))
    inside, name, depth = {}, None, 0
    for j, line in enumerate(new):
        names = _definitions(definitions, [line])
        if names:
            found = next(iter(names))
            name, depth = (found, _indent(line)) if found not in old_names else (None, 0)
            if name:
                inside[j] = name
            continue
        if name is None:
            continue
        if line.strip() == '{' and _indent(line) == depth and inside.get(j - 1) == name:
            inside[j] = name  # An opening brace on its own line (Allman style) belongs to the header.
        elif not line.strip() or _indent(line) > depth:
            inside[j] = name
        elif line.strip().startswith('}') and _indent(line) == depth:
            inside[j] = name
            name = None
        else:
            name = None
    return inside


def _enclosing(lines, index, definitions):
    """Name of the definition that contains lines[index], or None at top level."""
    depth = _indent(lines[index])
    for j in range(index - 1, -1, -1):
        names = _definitions(definitions, [lines[j]])
        if names and _indent(lines[j]) < depth:
            return next(iter(names))
    return None


def _span(lines, name, definitions):
    """Line indices of the named definition (header and deeper-indented body), or every line when unknown."""
    if name is None:
        return range(len(lines))
    for j, line in enumerate(lines):
        if name in _definitions(definitions, [line]):
            depth, end = _indent(line), j + 1
            while end < len(lines) and (not lines[end].strip() or _indent(lines[end]) > depth
                                        or lines[end].strip() in ('{', '}')):
                end += 1
            return range(j, end)
    return range(len(lines))


def _call_site(new, name, inside, within=None):
    """Index of the first call of the named helper outside new definitions (within the given lines), or None."""
    call = re.compile(r'\b' + re.escape(name) + r'\s*\(')
    lines = within if within is not None else range(len(new))
    return next((j for j in lines if j not in inside and call.search(new[j])), None)


def categorize(hunks, patterns, *, new_file=False, before=None, after=None):
    """Set `categories` on each hunk of one file. Moved lines are judged across the whole file."""
    reordered = _reordered(hunks, None if before is None else before.splitlines(), (after or '').splitlines(),
                           patterns.get('similar_line_ratio', SIMILAR_LINE_RATIO), patterns['definitions'])
    shared = bool(hunks) and any(fnmatch.fnmatchcase(hunks[0]['path'], glob) or fnmatch.fnmatchcase('/' + hunks[0]['path'], glob)
                                 for glob in patterns['shared_files'])
    value_patterns = patterns.get('new_values', ())
    exempt = not hunks or _value_exempt(hunks[0]['path'])
    old_lines = (before or '').splitlines()
    # A name the file already binds, or a line it already has with other numbers, is an existing value changed.
    existing, shapes = {_value_name(value_patterns, line) for line in old_lines} - {None}, {_shape(line) for line in old_lines}
    for hunk in hunks:
        changed = hunk['removed'] + hunk['added']
        found = set()
        predicates = patterns['access_predicates']
        if (_matches(patterns['access'], changed) or _matches(predicates, hunk['removed'])
                or any(_matches(predicates, [line]) and _matches(patterns['conditions'], [line]) for line in hunk['added'])):
            found.add('access')
        if _matches(patterns['visibility'], changed):
            found.add('visibility')
        if hunk['id'] in reordered:
            found.add('order')
        before, after = _definitions(patterns['definitions'], hunk['removed']), _definitions(patterns['definitions'], hunk['added'])
        if (_matches(patterns['signatures'], changed) and not new_file) or any(
                name in before and before[name] != lines for name, lines in after.items()):
            found.add('signatures')
        if _matches(patterns['error_types'], hunk['added']):
            found.add('signatures')  # A new exception or error type is a new public contract.
        statuses = patterns['statuses']
        if (_literals(patterns['messages'], hunk['removed']) - _literals(patterns['messages'], hunk['added'])
                or (_matches(statuses, hunk['removed']) or _matches(statuses, hunk['added'])) and not new_file):
            found.add('messages')
        if shared:
            found.add('shared_files')
        hunk['categories'] = sorted(found)
        hunk['formatting_only'] = not found and _layout(hunk['removed']) == _layout(hunk['added'])
        kept = {line.strip() for line in hunk['removed']}
        added = [line for line in hunk['added'] if line.strip() and line.strip() not in kept]
        hunk['structural'] = [kind for kind, present in zip(STRUCTURAL, (
            new_file, _matches(patterns.get('registrations', ()), added), _matches(patterns.get('global_handlers', ()), added)))
            if present]
        names = [] if exempt else [_value_name(value_patterns, line) for line in added if _shape(line) not in shapes]
        hunk['new_values'] = sorted({name for name in names if name and name not in existing})
    return hunks


def diff_hunks(files, patterns):
    """files: [(path, before or None, after or None)] -> every hunk with its categories, the values it introduces
    and the new values it repeats in several files."""
    result = []
    for path, before, after in sorted(files, key=lambda row: row[0]):
        result.extend(categorize(file_hunks(path, before, after), patterns, new_file=before is None,
                                 before=before, after=after))
    return _duplicated(result)


def revert(path, before, after, hunk_ids):
    """The file with the named hunks undone (their removed lines restored) and every other edit kept."""
    old, new = (before or '').splitlines(), (after or '').splitlines()
    old_kept, new_kept = (before or '').splitlines(keepends=True), (after or '').splitlines(keepends=True)
    owner = {}
    for hunk in file_hunks(path, before, after):
        for tag, i1, i2, j1, j2 in hunk['opcodes']:
            if tag != 'equal':
                owner[(i1, i2, j1, j2)] = hunk['id']
    lines = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        undo = tag == 'equal' or owner.get((i1, i2, j1, j2)) in hunk_ids
        lines.extend(old_kept[i1:i2] if undo and tag != 'equal' else new_kept[j1:j2])
    return ''.join(lines)
