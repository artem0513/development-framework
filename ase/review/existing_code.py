from collections import defaultdict
from functools import lru_cache
import keyword
import re

from .comments import GENERATED_FILE, comment_only_lines, language, unparsed
from .complexity import MAX_LINE_CHARACTERS, NOT_PRODUCTION, count, cut
from .hunks import NOT_NAMES, _block_end, _definitions, _enum_source, _indent, _openings, identifier_words
from .tracing import read_corpus

IDIOM_PLACES = 5
COPY_PLACES = 30
COPIED_LINES = 3
TELLING_NAMES = 5
SHARED_MARKS = 2
SIMILAR_NAME_WORDS = 2
SIMILAR_NAME_RATIO = 0.6
MAX_HITS = 3
EXCERPT_LINES = 6
HEADED = ('functions', 'types')
KEYWORDS = NOT_NAMES | set(keyword.kwlist) | {
    'bool', 'const', 'false', 'function', 'int', 'let', 'null', 'private', 'public', 'self', 'static', 'string', 'this',
    'true', 'undefined', 'var', 'void'}
LONG_ENOUGH = re.compile(r'(?:\W*\w){8}')
STRING = re.compile(r'''("[^"\n]*"|'[^'\n]*')''')
OWN_NAME = re.compile(r'(?<![.\w@])[a-z_]\w*(?!\w|\s*\()')
NAME = re.compile(r'[A-Za-z_]\w+')
IMPORT_OR_ITEM = re.compile(r'''(?:import|use|package|namespace)\s|from\s+\S+\s+import\b|(?:export\s.*|\}\s*)\bfrom\b|#include\b|'''
                            r'''(?:global\s+)?using\s+(?:static\s+)?[\w.]+\s*(?:=[^(]*)?;|'''
                            r'''(?:(?:(?:const|let|var|local)\s.*|\}\s*|\w+\s*)=\s*)?require\(\s*['"`]|[\w.'"/@-]+,?$''')
PROJECT_FILE = re.compile(r'\.(?:\w*proj|props|targets|slnx)$', re.IGNORECASE)
MARK = re.compile(r'''"([^"\n]{4,})"|'([^'\n]{4,})'|\b([A-Za-z_]\w*)\s*\(''')


def searched(path):
    return _enum_source(path) and (language(path) is not None or unparsed(path)) and not (
        NOT_PRODUCTION.search(path) or GENERATED_FILE.search(path) or PROJECT_FILE.search(path))


def _names(line):
    return set(NAME.findall(line)) - KEYWORDS


def _shape(line):
    return ''.join(part if index % 2 else OWN_NAME.sub(lambda name: name[0] if name[0] in KEYWORDS else '_', part)
                   for index, part in enumerate(STRING.split(line)))


def _marks(line):
    found = {('call', call) if call else ('literal', double or single) for double, single, call in MARK.findall(line)
             if call not in KEYWORDS}
    if LONG_ENOUGH.match(line) and _names(line):
        found |= {('line', line), ('line', _shape(line))}
    return found


def _new_lines(thing, hunk, lines):
    added = [number for tag, _, _, first, last in hunk['opcodes'] if tag != 'equal' for number in range(first, last)]
    kept = {line.strip() for line in hunk['removed']}
    if thing['kind'] == 'lines':
        return [number for number in added if (line := lines[number].strip()) and line not in kept
                and not IMPORT_OR_ITEM.match(line)]
    start = next((number for number in added if lines[number].strip()[:MAX_LINE_CHARACTERS] == thing['line']), None)
    if start is None:
        return []
    end = _block_end(lines, start)
    return [number for number in added if start <= number < end and lines[number].strip() not in kept]


def _homes(lines, starts):
    homes, outer, paragraph = [], [], 0
    for number, line in enumerate(lines):
        above = [start for start in outer if _indent(lines[start]) < _indent(line)]
        homes.append(above[-1] if above else paragraph)
        if re.search(r'\w', line):
            outer = [*above, number]
        elif not line.strip():
            paragraph = number + 1
    for start in starts:
        end = _block_end(lines, start)
        homes[start:end] = [start] * (end - start)
    return homes


def _telling(own, numbers):
    return len(set().union(*(_names(own[number][0]) for number in numbers))) >= TELLING_NAMES


def _repeats(thing, own, found, usual):
    repeated = {number for number, marks in found.items() if any(kind == 'line' for kind, _ in marks)}
    if len(repeated | usual) >= max(COPIED_LINES, len(own) / 2) and _telling(own, repeated | usual):
        repeated |= usual
    if thing['kind'] == 'lines' and len(repeated) < COPIED_LINES:
        return 0
    covered = (len(repeated) + sum(len(marks) / sum(kind != 'line' for kind, _ in own[number][1])
                                   for number, marks in found.items() if number not in repeated)) / len(own)
    if not repeated:
        shared = set().union(*found.values())
        literal = any(kind == 'literal' for kind, _ in shared)
        return (literal + covered) / 2 if len(shared) >= SHARED_MARKS and covered >= 1 / 3 else 0
    copied = _telling(own, repeated) and (len(repeated) >= COPIED_LINES or covered >= 1 / 2)
    return 1 + covered if copied or thing['kind'] == 'functions' and covered >= 2 / 3 else 0


def _similar(name, definitions, path):
    words = identifier_words(name)
    return [place + ' ' + line for other, other_words, other_path, place, line in definitions
            if len(words & other_words) >= max(SIMILAR_NAME_WORDS, SIMILAR_NAME_RATIO * len(words | other_words))
            and (other, other_path) != (name, path)][:MAX_HITS]


def _own_lines(things, hunks, lines, patterns, commented):
    by_id = {hunk['id']: hunk for hunk in hunks}
    named_here = {name for hunk in hunks for name in _definitions(patterns['definitions'], hunk['added'])}
    claimed, result = set(), {}
    for index, thing in sorted(enumerate(things), key=lambda row: row[1]['kind'] != 'functions'):
        path = by_id[thing['hunk']]['path']
        if path not in lines:
            continue
        numbers = [number for number in _new_lines(thing, by_id[thing['hunk']], lines[path]) if (path, number) not in claimed]
        claimed.update((path, number) for number in numbers)
        own = {}
        for number in numbers[1:] if thing['kind'] in HEADED and len(numbers) > 1 else numbers:
            line = lines[path][number].strip()
            marks = {mark for mark in _marks(line) if mark[0] != 'call' or mark[1] not in named_here}
            if marks and line not in commented(path):
                own[number] = (line, marks)
        result[index] = (path, numbers, own)
    return result


def _look_up(lines, wanted, names, patterns):
    places, definitions = {mark: [] for mark in wanted}, []
    words = {word for name in names for word in identifier_words(name)}
    named = re.compile('|'.join(sorted(words))) if words else None
    for path in sorted(lines) if wanted or named else ():
        for number, line in enumerate(lines[path]):
            for mark in _marks(line.strip()):
                if mark in places:
                    places[mark].append((path, number))
            if named and named.search(line.lower()):
                at = path + ':' + str(number + 1)
                definitions += [(name, identifier_words(name), path, at, line.strip()[:MAX_LINE_CHARACTERS])
                                for name in _definitions(patterns['definitions'], [line])]
    return places, definitions


def existing_code(things, hunks, texts, patterns):
    things = [*things, *({'hunk': hunk['id'], 'kind': 'lines', 'line': ''} for hunk in hunks)]
    lines = {path: text.splitlines() for path, text in texts.items() if searched(path)}
    commented = lru_cache(None)(lambda path: comment_only_lines(path, texts[path]))
    own_lines = _own_lines(things, hunks, lines, patterns, commented)
    names = {index: name for index in own_lines if things[index]['kind'] == 'functions'
             for name in _definitions(patterns['definitions'], [things[index]['line']])}
    places, definitions = _look_up(lines, {mark for _, _, own in own_lines.values() for _, marks in own.values()
                                           for mark in marks}, names.values(), patterns)
    homes_in = lru_cache(None)(lambda path: _homes(lines[path], _openings(
        [line.strip() if line.endswith(('{', '(', '=>')) else line for line in lines[path]], patterns['definitions'])[0]))
    listed, result = {}, [dict(thing) for thing in things]

    for index, (path, numbers, own) in own_lines.items():
        homes = defaultdict(lambda: (defaultdict(set), set(), set(), set()))
        numbers = set(numbers)
        spots = {mark: [spot for spot in places[mark] if spot[0] != path or spot[1] not in numbers]
                 for mark in set().union(*(marks for _, marks in own.values()))}
        for number, (_, marks) in own.items():
            around = path, homes_in(path)[number]
            for mark in marks:
                rare = len(spots[mark]) <= IDIOM_PLACES
                for other, at in spots[mark] if rare or mark[0] == 'line' and len(spots[mark]) <= COPY_PLACES else ():
                    home = other, homes_in(other)[at]
                    if home != around and lines[other][at].strip() not in commented(other):
                        found, usual, matched, copies = homes[home]
                        copies.add(around)
                        if rare:
                            found[number].add(mark)
                        else:
                            usual.add(number)
                        matched.add(at)
        hits = []
        for _, home in sorted((-score, home) for home, (found, usual, *_) in homes.items()
                              if (score := _repeats(things[index], own, found, usual))):
            *_, matched, copies = homes[home]
            again = [listed[copy, home] for copy in copies if (copy, home) in listed]
            shown = set().union(*again)
            block = things[index]['kind'] == 'lines' and shown and len(matched - shown) >= COPIED_LINES
            if len(again) == len(copies) and not block:
                for earlier in filter(None, again):
                    earlier |= {*sorted(matched - earlier)[:max(0, EXCERPT_LINES - 1 - len(earlier))]}
            elif len(hits) < MAX_HITS:
                hits.append((home, matched - shown if block else matched))
                for copy in copies:
                    listed[copy, home] = matched | shown if block else matched
                    listed.setdefault((home, copy), set())
        if hits:
            if things[index]['kind'] == 'lines':
                found, usual, *_ = homes[hits[0][0]]
                result[index]['line'] = own[min({*found, *usual})][0][:MAX_LINE_CHARACTERS]
            result[index]['hits'] = hits
        similar = _similar(names[index], definitions, path) if index in names else []
        if similar:
            result[index]['similar_names'] = similar
    for thing in result:
        if 'hits' in thing:
            thing['hits'] = [{'at': other + ':' + str(home + 1), 'excerpt': [
                str(at + 1) + ': ' + lines[other][at].strip()[:MAX_LINE_CHARACTERS]
                for at in sorted({home, *matched})[:EXCERPT_LINES]]} for (other, home), matched in thing['hits']]
    return [thing for thing in result if thing['line']]


def things_with_hits(root, hunks, paths, patterns):
    things, totals = count(hunks, patterns)
    texts = (read_corpus(root, filter(searched, sorted(paths))).texts if any(searched(hunk['path']) for hunk in hunks) else {})
    return existing_code(things, hunks, texts, patterns), cut(things, totals)
