"""Evidence for claims about code: citations that exist and lists a search reproduces.

A claim about how the system behaves ("not used", "nothing else calls it", "callers see the same
result") is a hypothesis until it rests on the code. Two forms are checkable here:
- a citation `path:line` names a line that exists in the source the claim is about; a path with a
  space or without an extension is cited in backticks;
- an enumeration states its search (`query`, literal text or `re:` and a regular expression) and
  lists every place the search finds, each with its effect: `requested` (the ticket's flow, the
  change a requirement asks for), `unchanged` (behaviour here stays the same), `changed`
  (behaviour changes here outside the ticket's flow: the owner's decision) or `unrelated` (the
  match is not a use of the traced code). The gate runs the same search, so a list that leaves a
  place out does not pass. Whether the query is the right one (indirect callers through an
  interface, a registration, reflection or configuration; other repositories; stored data) is the
  independent reviewer's judgment: its own searches run here too, and what no search here can
  reach is listed as unverified.
"""
import re

from ..state import text
from .justification_sessions import PATTERN_CITATION

EFFECTS = ('requested', 'unchanged', 'changed', 'unrelated')
REGEX_PREFIX = 're:'
MAX_QUERIES = 10
MAX_QUERY_CHARACTERS = 200
# More places than a reader can decide one by one is broad downstream impact: narrow the query or ask the owner.
MAX_PLACES = 300
MAX_WHY_CHARACTERS = 300
MAX_STEPS = 30
MAX_UNVERIFIED = 30
# Larger files are data or generated code, not callers a reader checks line by line; skipped files are reported.
MAX_FILE_BYTES = 1048576
# Characters of a line a regular expression reads; source lines are shorter, a minified bundle's are not.
MAX_PATTERN_LINE = 4000
# A web address in prose ("https://host:8443") is no source citation.
ADDRESS = re.compile(r'\w[\w+.-]*://\S+')
# A citation in backticks may hold any path: one with a space, or a file without an extension.
QUOTED = re.compile(r'`([^`\n]+:\d+)`')
# Line breaks as editors and git count them; str.splitlines also splits on form feeds and other separators.
LINE_BREAK = re.compile(r'\r\n|\r|\n')
UTF16_MARKS = (b'\xff\xfe', b'\xfe\xff')
# UTF-16 text without a byte-order mark: in mostly ASCII text nearly every other byte is zero; binary data is not.
UTF16_ZERO_SHARE = 0.95
# Text no real search is about: a pattern that matches it (or the empty string) matches anything.
GENERAL_PROBE = 'qz'


def nested_repeat(pattern):
    """True when an unbounded repetition holds another repetition at any depth, as in (a+)+ or ((a+)b)*: such a
    pattern can take exponential time on a short line."""
    from re import _constants as constants, _parser as parser
    repeats = {constants.MAX_REPEAT, constants.MIN_REPEAT}

    def parts(value):
        found, stack = [], [value]
        while stack:
            item = stack.pop()
            if isinstance(item, parser.SubPattern):
                found.append(item)
            elif isinstance(item, (list, tuple)):
                stack.extend(item)
        return found

    def repeats_inside(items):
        return any((op in repeats and value[1] > 1) or any(repeats_inside(part) for part in parts(value))
                   for op, value in items)

    def nested(items):
        return any((op in repeats and value[1] == constants.MAXREPEAT and repeats_inside(value[2]))
                   or any(nested(part) for part in parts(value)) for op, value in items)
    return nested(parser.parse(pattern))


def place(value):
    """(path, line) of an `at` such as "src/My Module/x.cs:12" (split at its last colon, / separators), or None."""
    if not isinstance(value, str) or ':' not in value:
        return None
    path, _, line = value.strip().strip('`').rpartition(':')
    path = path.strip().replace('\\', '/').removeprefix('./')
    if not path or not (line.isascii() and line.isdecimal()) or int(line) < 1:
        return None
    return path, int(line)


def at_key(value):
    found = place(value)
    return None if found is None else found[0] + ':' + str(found[1])


def citations(text_value):
    """The `path:line` citations in a text: backticked ones, then bare ones in the rest (web addresses left out)."""
    quoted = QUOTED.findall(text_value)
    rest = ADDRESS.sub(' ', QUOTED.sub(' ', text_value))
    return quoted + PATTERN_CITATION.findall(rest)


def cites(text_value):
    return isinstance(text_value, str) and bool(citations(text_value))


def validate_queries(value, name):
    if (not isinstance(value, list) or not 1 <= len(value) <= MAX_QUERIES
            or not all(isinstance(item, str) and item.strip() and len(item) <= MAX_QUERY_CHARACTERS for item in value)):
        raise ValueError(name + ' query lists 1 to ' + str(MAX_QUERIES) + ' searches of at most '
                         + str(MAX_QUERY_CHARACTERS) + ' characters each (literal text, or re: and a regular expression)')
    for item in value:
        if item.startswith(REGEX_PREFIX):
            pattern = item[len(REGEX_PREFIX):]
            try:
                re.compile(pattern)
            except re.error as error:
                raise ValueError(name + ' query ' + item + ' is not a valid regular expression: ' + str(error)) from None
            if nested_repeat(pattern):
                raise ValueError(name + ' query ' + item + ' repeats a repeated group, which can take exponential time: '
                                 'write it without the nested repetition, or as literal text')
    return value


def validate_enumeration(value, name, approvable=False):
    """{"query": [...], "places": [{"at": "path:line", "effect": ..., "why": ...}], "unverified"?: text}; approvable:
    the record may carry the owner's `owner_approval` of broad impact."""
    allowed = {'query', 'places', 'unverified', *(('owner_approval',) if approvable else ())}
    if not isinstance(value, dict) or not {'query', 'places'} <= set(value) <= allowed:
        raise ValueError(name + ' holds query (the searches you ran), places (every place they find, each with its '
                         'effect and why) and optionally unverified (what these searches cannot reach)'
                         + (' and owner_approval (the owner\'s decision on broad impact)' if approvable else ''))
    validate_queries(value['query'], name)
    places = value['places']
    if not isinstance(places, list) or len(places) > MAX_PLACES:
        raise ValueError(name + ' places is a list of at most ' + str(MAX_PLACES) + ' places')
    seen = set()
    for row in places:
        if (not isinstance(row, dict) or set(row) != {'at', 'effect', 'why'} or at_key(row['at']) is None
                or at_key(row['at']) in seen):
            raise ValueError(name + ' places each give at (a unique path:line), effect and why')
        seen.add(at_key(row['at']))
        if row['effect'] not in EFFECTS:
            raise ValueError(name + ' place ' + row['at'] + ' effect is one of: ' + ', '.join(EFFECTS))
        text(row['why'], name + ' place why', limit=MAX_WHY_CHARACTERS)
    if 'unverified' in value:
        text(value['unverified'], name + ' unverified', limit=2000)
    approval = value.get('owner_approval')
    if approval is not None and not (
            isinstance(approval, str) and approval.startswith('prompt:')
            or isinstance(approval, dict) and set(approval) == {'ref', 'quote'}
            and all(isinstance(approval[key], str) and approval[key].strip() for key in approval)):
        raise ValueError(name + ' owner_approval is prompt:<id> or {"ref": ..., "quote": the owner\'s exact words}')
    return value


def validate_trace(value):
    """The analysis before code: the path walked from entry to consumers, its entry points and consumers listed by
    search, and what was not verified."""
    if not isinstance(value, dict) or set(value) != {'path', 'entry_points', 'consumers', 'unverified'}:
        raise ValueError('intent.trace holds path (the steps from entry point to consumer, each path:line and what '
                         'happens there), entry_points and consumers (each a query and every place it finds) and '
                         'unverified (what you could not check, or an empty list)')
    steps = value['path']
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS or not all(cites(step) for step in steps):
        raise ValueError('intent.trace path lists 1 to ' + str(MAX_STEPS) + ' steps, each citing path:line')
    for step in steps:
        text(step, 'intent.trace path step', limit=MAX_WHY_CHARACTERS)
    for field in ('entry_points', 'consumers'):
        validate_enumeration(value[field], 'intent.trace ' + field)
    unverified = value['unverified']
    if not isinstance(unverified, list) or len(unverified) > MAX_UNVERIFIED:
        raise ValueError('intent.trace unverified lists at most ' + str(MAX_UNVERIFIED) + ' items')
    for item in unverified:
        text(item, 'intent.trace unverified item', limit=MAX_WHY_CHARACTERS)
    return value


class Corpus:
    """The text files of one version of the repository, as the gate reads and searches them. `texts` is a mapping or
    a function returning (mapping, skipped paths), read on first use."""

    def __init__(self, texts, skipped=()):
        self._source, self._texts, self._skipped = texts, None, sorted(skipped)
        if not callable(texts):
            self._texts = texts
        self._lines, self._hits = {}, {}

    def _load(self):
        if self._texts is None:
            self._texts, skipped = self._source()
            self._skipped = sorted(skipped)
        return self._texts

    @property
    def texts(self):
        return self._load()

    @property
    def skipped(self):
        self._load()
        return self._skipped

    def lines(self, path):
        if path not in self._lines:
            content = self.texts.get(path)
            self._lines[path] = None if content is None else LINE_BREAK.split(
                content[:-2] if content.endswith('\r\n') else content[:-1] if content.endswith(('\n', '\r')) else content)
        return self._lines[path]

    def exists(self, path, line):
        lines = self.lines(path.replace('\\', '/'))
        return lines is not None and 1 <= line <= len(lines)

    def hits(self, queries):
        """Every `path:line` where one of the queries matches, in path and line order."""
        key = tuple(queries)
        if key not in self._hits:
            self._hits[key] = self._search(queries)
        return list(self._hits[key])

    def _search(self, queries):
        matchers = []
        for query in queries:
            if query.startswith(REGEX_PREFIX):
                # A regular expression reads the first MAX_PATTERN_LINE characters of a line, which bounds a slow pattern
                # on a minified line (nested repetition is refused when the query is validated); literal text reads all.
                matchers.append(lambda line, search=re.compile(query[len(REGEX_PREFIX):]).search:
                                search(line, 0, MAX_PATTERN_LINE))
            else:
                matchers.append(lambda line, literal=query: literal in line)
        found = []
        for path in sorted(self.texts):
            for number, line in enumerate(self.lines(path), 1):
                if any(match(line) for match in matchers):
                    found.append(path + ':' + str(number))
        return found


def _utf16_without_mark(raw):
    """'utf-16-le' or 'utf-16-be' for text saved as UTF-16 without a byte-order mark (every other byte zero), or None
    for binary content."""
    sample = raw[:4096] if len(raw) % 2 == 0 else raw[:4095]
    if len(sample) < 4:
        return None
    for encoding, zeros in (('utf-16-le', sample[1::2]), ('utf-16-be', sample[0::2])):
        if zeros.count(0) >= len(zeros) * UTF16_ZERO_SHARE:
            return encoding
    return None


def read_texts(root, paths, replaced=None):
    """(texts, skipped) of the text files among `paths` under `root`; `replaced` maps a path to the text to use
    instead (a base version), or to None to leave it out."""
    texts, skipped = {}, []
    replaced = replaced or {}
    for path in paths:
        if path in replaced:
            if replaced[path] is not None:
                texts[path] = replaced[path]
            continue
        try:
            with open(root / path, 'rb') as stream:
                raw = stream.read(MAX_FILE_BYTES + 1)
        except OSError:
            continue
        utf16 = raw.startswith(UTF16_MARKS)
        if b'\0' in raw and not utf16:
            encoding = _utf16_without_mark(raw)
            if encoding is None:
                continue  # Binary content holds no line a caller could be on.
            if len(raw) > MAX_FILE_BYTES:
                skipped.append(path)
                continue
            try:
                texts[path] = raw.decode(encoding)
            except UnicodeError:
                skipped.append(path)
            continue
        if len(raw) > MAX_FILE_BYTES:
            skipped.append(path)
            continue
        try:
            texts[path] = raw.decode('utf-16' if utf16 else 'utf-8')
        except UnicodeError:
            skipped.append(path)
    return texts, skipped


def read_corpus(root, paths, replaced=None):
    """The text files among `paths` under `root`, read when first searched."""
    paths = list(paths)
    return Corpus(lambda: read_texts(root, paths, replaced))


def missing_citations(text_value, *corpora):
    """The `path:line` citations in a text that name no existing line in any of the given versions."""
    missing = []
    for citation in citations(text_value):
        found = place(citation)
        if not found or not any(corpus.exists(*found) for corpus in corpora):
            missing.append(citation)
    return missing


def enumeration_problems(value, name, corpus, *also, broad=None, removal=True):
    """What the enumeration leaves out or cites wrongly against the version it describes (`also`: other versions a
    cited place may come from). broad: True when the owner approved a change whose search finds more places than one
    reader can decide, so they are not listed one by one (reported as unverified); None when the record allows no such
    approval."""
    problems = []
    found = corpus.hits(value['query'])
    # A search that finds nothing here but something in another version proves "nowhere" (a removal left no use).
    if not found:
        if not any(version.hits(value['query']) for version in also):
            return [name + ' query finds no place in any version: search for text that is there (the changed code\'s '
                    'own name); a list of nothing proves nothing']
        if not removal:
            return [name + ' query finds no place in the current version: search for the changed code as it is now; '
                    'only a removed function leaves no place']
    if len(found) > MAX_PLACES and not broad:
        return [name + ' query finds ' + str(len(found)) + ' places, more than ' + str(MAX_PLACES) + ' one reader can '
                'decide: search for the changed code\'s own name (a qualified call, the member name)'
                + ('' if broad is None else ', or take this broad impact to the owner and record their reply as the '
                   'list\'s owner_approval, with an unverified note')]
    listed = {at_key(row['at']) for row in value['places']}
    if len(found) > MAX_PLACES:
        found = []  # Owner-approved broad impact: only the places listed are checked.
    left_out = [key for key in found if key not in listed]
    if left_out:
        problems.append(name + ' leaves out ' + str(len(left_out)) + ' place(s) its own query finds ('
                        + ', '.join(left_out[:10]) + (' ...' if len(left_out) > 10 else '') + '): give each its effect '
                        'and why (unrelated when the match is not a use of the traced code)')
    wrong = [key for key in sorted(listed) if not any(version.exists(*place(key)) for version in (corpus, *also))]
    if wrong:
        problems.append(name + ' cites lines that do not exist: ' + ', '.join(wrong[:10]))
    return problems


def general(query):
    """True for a regular expression that matches any text, so it searches for nothing in particular."""
    if not query.startswith(REGEX_PREFIX):
        return False
    search = re.compile(query[len(REGEX_PREFIX):]).search
    return bool(search('') or search(GENERAL_PROBE))


def subject_problems(value, name, lines, units):
    """An enumeration about a change searches for what the change touches: a unit's name or one of its lines."""
    for query in value['query']:
        if general(query):
            return [name + ' query ' + query + ' matches any text: search for the changed code itself']
        if query.startswith(REGEX_PREFIX):
            search = re.compile(query[len(REGEX_PREFIX):]).search
            # A pattern is about the unit when it finds the unit's name or a call of it.
            if any(search(line) for line in lines) or any(search(unit) or search(unit + '(') for unit in units):
                return []
        elif (any(query in line for line in lines)
              or any(re.search(r'(?<!\w)' + re.escape(unit) + r'(?!\w)', query) for unit in units)):
            return []
    return [name + ' query does not search for what this hunk changes: include the name of '
            + (', '.join(units) if units else 'the code it changes') + ' or text of its changed lines']
