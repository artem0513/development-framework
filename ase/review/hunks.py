"""Diff hunks with stable ids and heuristic detection of protected change categories.

The engine is language-agnostic: categories are found by line patterns and path globs that a
project can tune in `.devframework/config.toml` under `[change_justification]`. Detection only
decides which hunks need an owner approval in the change ledger, which add a file, a registration or a
global handler (each needs an implements chain), which introduce a value, a condition over members of a known set,
defensive code or a task-named member of a shared helper (each needs a search record), which change an existing
function or a failure line (each needs the complete list of its callers) and which repeat such a value or condition
in several files; it never approves anything.
A false positive is resolved by an approval or by tuning the project patterns, never by a skip.
"""
import bisect
from collections import Counter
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
# A project file larger than this is a generated bundle or data, not where the project defines an enum type.
ENUM_SOURCE_LIMIT_BYTES = 1048576
# Shorter words of a name (get, set, for, to) say nothing about the scope it was named for.
MIN_NAME_WORD = 4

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
# One member of a known set: an enum member reached through type names only (FileType.Archive,
# Models.FileType.ARCHIVE), not a property of a variable (result.Errors.Count) or of a framework object (Model.Customer,
# Request.Method), not a call and not a sentinel or size (String.Empty, DateTime.MinValue, Items.Count); or a short
# string literal without spaces ('pdf', ".csv"), not a name `typeof` returns. Group-free, so a pattern can repeat it.
AMBIENT_OBJECTS = (r'(?:Model|ViewBag|ViewData|TempData|Request|Response|User|HttpContext|Session|Environment|Math|DateTime|'
                   r'DateTimeOffset|Guid|String|Console|Process|Thread)')
ENUM_MEMBER = (r'(?<![\w.])(?!' + AMBIENT_OBJECTS + r'\.)(?:[A-Z]\w*\.)+'
               r'(?!(?:Empty|MinValue|MaxValue|Zero|NaN|Now|UtcNow|Today|Count|Length|HasValue)(?![\w.]))'
               r'[A-Za-z_]\w*(?![\w.])(?!\s*\()')
TYPEOF_NAMES = r'(?:string|number|boolean|object|function|undefined|symbol|bigint)'
STRING_MEMBER = (r"""(?:'(?!""" + TYPEOF_NAMES + r"""')\.?[A-Za-z][\w.\-/]{0,63}'|"(?!""" + TYPEOF_NAMES
                 + r'''")\.?[A-Za-z][\w.\-/]{0,63}")''')
MEMBER = r'(?:' + ENUM_MEMBER + '|' + STRING_MEMBER + ')'
# Members joined in one arm or pattern: case A | B, case A, B, A or B =>.
MEMBERS = MEMBER + r'(?:\s*(?:,|\||\bor\b)\s*(?:not\s+)?' + MEMBER + r')*'
# A condition that spells out part of a set: an exclusion (!= X, is not X) or a membership test or list over literal
# members. The same one in several files restates a set that one mapping or list could hold; a single equality or a
# switch arm selects one case and is not counted as a repeat.
SET_SPELLING = re.compile(r'^\s*(?:!==?|is\s+not\b)|\b(?:in|IN)\s*[(\[{]|\.\s*(?:includes|Contains)\s*\(|^\s*[\[{]')
# A switch arm (`case A.X | A.Y:`, `A.X or A.Y =>`): it selects one case even with several members.
SWITCH_ARM = re.compile(r'^\s*case\b|(?:=>|->|:)\s*$')
# The comment syntax of a file's language: each key names a DEFAULT_PATTERNS list of whole-line comment openings.
COMMENT_SYNTAX = {'slash_comments': ('.cs', '.java', '.kt', '.scala', '.go', '.rs', '.c', '.cc', '.cpp', '.h', '.hpp', '.swift',
                                     '.php', '.dart', '.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs', '.vue', '.svelte', '.css',
                                     '.scss', '.less', '.cshtml', '.razor'),
                  'hash_comments': ('.py', '.ps1', '.psm1', '.sh', '.bash', '.rb', '.pl'),
                  'markup_comments': ('.html', '.htm', '.cshtml', '.razor', '.vue', '.svelte', '.xaml'),
                  'sql_comments': ('.sql',)}
# Schema migration folders, where a project keeps its schema changes, SQL included: Migrations (EF, Django,
# Laravel), db/migrate (Rails), db/migration (Flyway), alembic/versions.
MIGRATION_PATH = r'(?:^|/)(?:[Mm]igrations|db/migrat(?:e|ion)|alembic/versions)/'
# Code a tool writes (generated migrations, designers, generated sources) carries the tool's own comments; so does a
# file whose first lines hold a generator's marker as a comment of its own.
GENERATED_FILE = re.compile(r'(?:^|/)(?:[Mm]igrations|alembic/versions|generated|__generated__)/'
                            r'|\.(?:[Dd]esigner|g|g\.i|generated)\.\w+$|_pb2(?:_grpc)?\.py$|\.pb\.go$')
GENERATED_MARK = re.compile(r'^\s*(?://+|#|/\*+|\*|<!--)\s*(?:<auto-generated|Code generated .* DO NOT EDIT|@generated\b)')
GENERATED_MARK_LINES = 20  # a generator's marker heads the file
# Files whose own language is SQL, styles, a container build or a template, and migrations: a block of that language
# there is the file's own code, not code held in a string of another language. PHP counts as a template only as one.
LANGUAGE_FILE = re.compile(r'\.(?:sql|psql|css|scss|sass|less|dockerfile)$|(?:^|/)(?:Dockerfile|Containerfile)(?:\.[\w.-]+)?$'
                           r'|\.(?:blade\.php|phtml|erb|hbs|handlebars|mustache|ejs|j2|jinja2?|liquid|twig|mjml|xslt?|mdx|'
                           r'njk|pug|haml)$|(?:^|/)(?:views|templates)/[^/]*\.php$|' + MIGRATION_PATH, re.IGNORECASE)
# Documentation mentions project settings without changing a project.
DOCUMENT_FILE = re.compile(r'\.(?:md|rst|adoc)$', re.IGNORECASE)
# A string of another language spans lines: one line of SQL or markup in a string is a value, not a block of code.
EMBEDDED_MIN_LINES = 2
# Files of one family can share one definition of a set; a server and a client in two languages cannot.
LANGUAGE_FAMILIES = {'web': ('.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs', '.vue', '.svelte', '.html', '.htm'),
                     'dotnet': ('.cs', '.cshtml', '.razor')}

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
    # Added lines whose condition selects members of an enum or a fixed set; group 1 holds the members. A
    # comparison (== X, != X, 'x' ==, .Equals(X), is [not] FileType.X), a membership test over literal members (in (...)
    # outside a for loop, [...].includes, {...}.Contains), a switch arm (case X:, X =>, X ->) and a new list of members
    # of one enum.
    'member_conditions': [r'(?<![<>=!])[!=]==?\s*(' + MEMBERS + ')',
                          r'\bis(?:\s+not)?\s+\(?\s*(' + ENUM_MEMBER + r'(?:\s+or\s+(?:not\s+)?' + ENUM_MEMBER + r')*)',
                          r'(' + STRING_MEMBER + r')\s*[!=]==?(?![=>])',
                          r'\.\s*Equals\s*\(\s*(' + MEMBER + r')\s*\)',
                          r'^(?!\s*(?:async\s+)?for\b).*?\b(?:in|IN)\s*[(\[{]\s*(' + MEMBERS + r')\s*,?\s*[)\]}]',
                          r'\[\s*(' + MEMBERS + r')\s*,?\s*\]\s*\.\s*includes\s*\(',
                          r'\{\s*(' + MEMBERS + r')\s*,?\s*\}\s*\)?\s*\.\s*Contains\s*\(',
                          r'^\s*case\s+(' + MEMBERS + r')\s*(?:(?:when|if)\b[^:]*)?:',
                          r'^\s*(' + MEMBERS + r')\s*(?:=>|->)',
                          r'[\[{]\s*(((?:[A-Za-z_]\w*\.)*[A-Z]\w*)\.\w+(?:\s*,\s*\2\.\w+)+)\s*,?\s*[\]}]'],
    # Definitions of an enum type, group 1 its name (C#, TypeScript, Java and Kotlin `enum`, Python Enum classes): a
    # condition repeated in several files counts only for members of a type the project defines as an enum, since
    # `CurrentTenant.Id` or `Validators.required` read like enum members too.
    'enum_definitions': [r'\benum\s+(?:class\s+)?([A-Z]\w*)',
                         r'^\s*class\s+([A-Z]\w*)\s*\([^)]*\b(?:Enum|IntEnum|StrEnum|Flag|IntFlag)\s*[,)]'],
    # Added lines that handle a failure or a cancellation the callee path may already handle: a catch or except
    # clause, a promise catch, an explicit cancellation check. Whether one is needed is read from that path and the
    # sibling call sites, so a hunk with one records that search.
    'defensive': [r'^\s*(?:\}\s*)?catch\b', r'^\s*except\b', r'\.\s*catch\s*\(', r'\bcatchError\s*\(', r'\bsuppress\s*\(',
                  r'\bThrowIfCancellationRequested\s*\(', r'\bIsCancellationRequested\b', r'\bthrowIfAborted\s*\(',
                  r'\??\.\s*aborted\b'],
    # Lines that decide what callers see when code fails: a throw or raise statement that names an error (a bare
    # rethrow keeps what they see; prose that mentions a throw names none) and a null-like return. One that appears in
    # or disappears from an existing code file asks for a search record of the callers that rely on it.
    'failure_contract': [r'\bthrow\s+(?:new\s+)?[A-Za-z_$][\w$.]*\s*(?:[(;]|$)', r'^\s*raise\s+[A-Za-z_][\w.]*\s*(?:\(|$|from\s)',
                         r'\breturn\s+(?:null|None|undefined|nil|default)\s*;?\s*$', r'\breturn\s+default\s*\([^)]*\)\s*;?\s*$'],
    # Whole lines that open a code comment, by the syntax of the file's language (COMMENT_SYNTAX): the owner allows
    # no new comment in code. Code that holds the characters (a URL, #region, a shebang, n--) is no comment.
    'slash_comments': [r'^\s*(?://|/\*)'],
    'hash_comments': [r'^\s*(?:#(?!!)|<#)'],
    'markup_comments': [r'^\s*(?:<!--|@\*)'],
    'sql_comments': [r'^\s*--'],
    # Comment lines a tool reads (build constraints, type and lint pragmas, encodings, generator markers, script
    # requirements, editor regions): code for a tool, not prose, so no added comment.
    'comment_directives': [r'^\s*//\s*(?:go:|\+build\b|nolint\b|NOLINT|Code generated .* DO NOT EDIT|MARK:|swiftlint:|'
                           r'biome-ignore|@flow\b|@vitest-environment\b|#(?:end)?region\b)', r'^\s*//(?:end)?region\b',
                           r'^\s*///\s*<reference\b',
                           r'^\s*(?://|/\*+)\s*(?:@ts-|eslint|stylelint-|prettier-ignore|istanbul\s|c8\s|tslint|'
                           r'noinspection|ReSharper\s|NOSONAR|@jest-environment\b)',
                           r'^\s*#\s*(?:-\*-|noqa\b|shellcheck\b|vim:|(?:type|pragma|pylint|mypy|fmt|isort|flake8|'
                           r'pyright|ruff|frozen_string_literal|rubocop|encoding|coding)\s*[:=])',
                           r'^\s*#(?:Requires|region|endregion)\b', r'^\s*--\s*(?:liquibase|changeset|rollback)\b'],
    # The project's test layout, not a comment to remove: Arrange/Act/Assert or Given/When/Then markers in a test file.
    'test_markers': [r'^\s*(?://|#)\s*(?:Arrange|Act|Assert|Given|When|Then)\b'],
    # Lines of another language held in a string of the code: SQL clauses (not a key or a field named like one), CSS
    # declarations, HTML elements (a line break joining text is no markup block). A block of them (EMBEDDED_MIN_LINES)
    # asks where the project keeps code in that language.
    'embedded_code': [r'^\W*(?:SELECT|INSERT\s+INTO|UPDATE|DELETE\s+FROM|MERGE\s+INTO|FROM|(?:INNER\s+|LEFT\s+|RIGHT\s+|'
                      r'FULL\s+|CROSS\s+)?JOIN|WHERE|GROUP\s+BY|ORDER\s+BY|HAVING|VALUES|SET)\b(?!\s*[:=])',
                      r'^\s*[a-z]+(?:-[a-z]+)+\s*:\s*[^;{}]+;\s*$',
                      r'</?(?:html|body|div|span|table|thead|tbody|tr|td|th|ul|ol|li|p|h[1-6]|form|input|button|label|'
                      r'section|article|header|footer|nav|img|strong|em)(?=[\s/>])[^<>]*>'],
    # Lines that change a project's shape: its SDK or target framework, a framework reference, or internals exposed to
    # an assembly that is not a test, test support or a benchmark (or the mocking proxy tests use).
    'project_shapes': [r'<Project\s+Sdk\s*=', r'<TargetFrameworks?\b', r'<FrameworkReference\b',
                       r'InternalsVisibleTo\b(?![^\n]*?(?:Tests?|Specs?|Testing|Benchmarks?|DynamicProxyGenAssembly2)\b)'],
    # Shared helper files (globs): extension classes, utility or helper modules and base types whose members serve
    # every caller.
    'helper_files': ['*Extensions.*', '*Helper.*', '*Helpers.*', '*Util.*', '*Utils.*', '*Utilities.*', '*helper.*',
                     '*helpers.*', '*util.*', '*utils.*', '*/Extensions/*', '*/Helpers/*', '*/helpers/*', '*/Utils/*',
                     '*/utils/*', '*/common/*', '*/Common/*', '*/shared/*', '*/Shared/*', '*Base.*', '*/base.*'],
}
# What a hunk adds to the structure of the code base; without an implements chain it is flagged at the gate.
STRUCTURAL = ('new_file', 'registration', 'global_handler', 'project_shape')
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
        if key not in ('shared_files', 'ablation_links', 'helper_files'):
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


def _without_messages(patterns, line):
    """A stripped line with its message literals blanked."""
    for pattern in patterns.get('messages', ()):
        line = re.sub(pattern, '""', line)
    return line.strip()


def _value_exempt(path):
    from ..ci_check import TEST_PATH
    return bool(TEST_PATH.search(path) or VALUE_EXEMPT.search(path))


def _comment_syntax(patterns, path):
    """The whole-line comment openings of the file's language ([] for a file of no known code language)."""
    return [pattern for key, extensions in COMMENT_SYNTAX.items() if path.lower().endswith(extensions)
            for pattern in patterns.get(key, ())]


def _comments(patterns, path, added, gone, new_lines):
    """Comment lines a hunk adds to a code file, when it adds more than it removes: an existing comment edited with
    its code is no new one. Generated code, tool directives and a test's Arrange/Act/Assert markers are left out;
    diff_hunks then drops one that only moved."""
    from ..ci_check import TEST_PATH
    syntax = _comment_syntax(patterns, path)
    if not syntax or GENERATED_FILE.search(path) or any(GENERATED_MARK.search(line) for line in new_lines[:GENERATED_MARK_LINES]):
        return []
    exempt = [*patterns.get('comment_directives', ()), *(patterns.get('test_markers', ()) if TEST_PATH.search(path) else ())]

    def comment(line):
        return _matches(syntax, [line]) and not _matches(exempt, [line])
    new = [line.strip() for line in added if comment(line)]
    return new if len(new) > sum(map(comment, gone)) else []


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


def _member(token):
    """One spelling per member: a string in single quotes, an enum member as Type.Member without its namespace."""
    return "'" + token[1:-1] + "'" if token[0] in '\'"' else '.'.join(token.split('.')[-2:])


def _members(patterns, lines):
    """{member: whether a condition that spells out part of a set selects it} for the conditions on these lines. A
    line whose conditions, other than a switch arm, select two or more members of one type (t == A.X || t == A.Y)
    spells out part of that set."""
    found = {}
    for line in lines:
        selected, joined = {}, set()
        for pattern in patterns:
            for match in re.finditer(pattern, line):
                text = match.group(1) if match.groups() else match.group(0)
                spelled = SET_SPELLING.search(match.group(0)) is not None
                arm = SWITCH_ARM.search(match.group(0)) is not None
                for token in re.finditer(MEMBER, text or ''):
                    member = _member(token.group(0))
                    selected[member] = selected.get(member, False) or spelled
                    if not arm:
                        joined.add(member)
        types = [member.split('.')[0] for member in joined if not member.startswith("'")]
        for member, spelled in selected.items():
            several = member in joined and not member.startswith("'") and types.count(member.split('.')[0]) > 1
            found[member] = found.get(member, False) or spelled or several
    return found


def _enum_source(path):
    """Whether a file can define the project's enum types: code, not documentation, data or configuration."""
    return not (_value_exempt(path) or CONFIGURATION_FILE.search(path))


def enum_types(texts, patterns):
    """Names of the enum types these file contents define."""
    definitions = patterns.get('enum_definitions', ())
    return {match.group(1) if match.groups() else match.group(0) for text in texts
            for line in (text or '').splitlines() for pattern in definitions for match in re.finditer(pattern, line)}


def project_enums(root, patterns, paths=None):
    """defined(names): those of the names a code file of the project at root defines as an enum. paths: the
    project's files relative to root (default: what Git lists, tracked or untracked and not ignored). Files are
    read only when a condition repeats, and only those that mention a wanted name."""
    def defined(names):
        listed = paths
        if listed is None:
            import subprocess
            from ..inspection import safe_git_bytes
            try:
                listed = safe_git_bytes(root, 'ls-files', '--cached', '--others', '--exclude-standard', '-z')
                listed = [name for name in listed.decode('utf-8', 'surrogateescape').split('\0') if name]
            except (OSError, ValueError, subprocess.SubprocessError):
                listed = []  # Not a Git checkout: only the diff's own files show which types are enums.
        found = set()
        for path in sorted(listed):
            if found >= set(names):
                break
            if not _enum_source(path):
                continue
            file = Path(root) / path
            try:
                if not file.is_file() or file.stat().st_size > ENUM_SOURCE_LIMIT_BYTES:
                    continue
                text = file.read_text(encoding='utf-8', errors='replace')
            except (OSError, ValueError):  # unreadable, or a name the file system cannot encode
                continue
            wanted = {name for name in set(names) - found if name in text}
            if wanted:
                found |= enum_types([text], patterns) & wanted
        return found
    return defined


def _family(path):
    suffix = Path(path).suffix.lower()
    return next((name for name, suffixes in LANGUAGE_FAMILIES.items() if suffix in suffixes), suffix)


# The start of a `duplicated_values` note for a repeated condition over enum members; a repeated value reads `x = V`.
REPEATED_CONDITION = 'a condition on '


def _duplicated(hunks, defined):
    """Mark hunks that set one property to the same new value, or spell out the same part of the set of an enum the
    project defines (an exclusion or a membership list), in two or more code files (of one language family for a
    set): consumers repeating a default one shared component could hold once, or restating a set the project may
    already define. defined(names): those of the type names the project defines as enums."""
    names = {name for hunk in hunks for name in hunk.get('new_values', [])}
    found, sets = {}, {}
    for hunk in hunks:
        hunk['duplicated_values'] = []
        if hunk.get('opaque') or _value_exempt(hunk['path']) or CONFIGURATION_FILE.search(hunk['path']):
            continue
        for member in hunk.get('set_conditions', []):
            sets.setdefault((member, _family(hunk['path'])), {}).setdefault(hunk['path'], []).append(hunk)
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
                found.setdefault((target.split('.')[-1] + ' = ' + value, ''), {}).setdefault(hunk['path'], []).append(hunk)
    repeated = {key: paths for key, paths in sets.items() if len(paths) > 1}
    enums = defined({member.split('.')[0] for member, _ in repeated}) if repeated else set()
    for (member, family), paths in repeated.items():
        if member.split('.')[0] in enums:
            found[(REPEATED_CONDITION + member, family)] = paths
    for (label, _), paths in found.items():
        if len(paths) > 1:
            note = f'{label} in {len(paths)} files'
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


def _openings(lines, definitions):
    """(line indices, (name, indent) per index) of the lines that open a definition, read once per file."""
    found = [(index, next(iter(names)), _indent(line)) for index, line in enumerate(lines)
             for names in [_definitions(definitions, [line])] if names]
    return [row[0] for row in found], [(row[1], row[2]) for row in found]


def _unit_at(lines, openings, index):
    """The definition a line opens or sits in (as `_enclosing` finds it), from the file's openings."""
    starts, rows = openings
    position = bisect.bisect_right(starts, index)
    if position and starts[position - 1] == index:
        return rows[position - 1][0]
    depth = _indent(lines[index])
    for name, indent in reversed(rows[:position]):
        if indent < depth:
            return name
    return None


def _changed_units(hunk, old, new, existing, new_inside, openings):
    """Existing functions or methods whose lines this hunk changes or removes: their callers may see another result."""
    units = set()
    for tag, i1, i2, j1, j2 in hunk['opcodes']:
        if tag == 'equal':
            continue
        for lines, found, indices in ((old, openings[0], range(i1, i2)),
                                      (new, openings[1], (j for j in range(j1, j2) if j not in new_inside))):
            units.update(filter(None, (_unit_at(lines, found, index) for index in indices)))
    return sorted(units & existing)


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
    value_patterns, condition_patterns = patterns.get('new_values', ()), patterns.get('member_conditions', ())
    exempt = not hunks or _value_exempt(hunks[0]['path'])
    # Configuration files hold conditions of their own tools (a pipeline step, a build target), not code's sets.
    exempt_conditions = exempt or bool(CONFIGURATION_FILE.search(hunks[0]['path']))
    old_lines, new_lines = (before or '').splitlines(), (after or '').splitlines()
    # A name the file already binds, or a line it already has with other numbers, is an existing value changed.
    existing, shapes = {_value_name(value_patterns, line) for line in old_lines} - {None}, {_shape(line) for line in old_lines}
    old_texts = {line.strip() for line in old_lines}
    # A line the file has more often than before is new there, one it has less often is gone; one that only moved or
    # was re-indented is neither.
    appeared = Counter(line.strip() for line in new_lines) - Counter(line.strip() for line in old_lines)
    # What callers see on failure is the error raised or the null returned; the text it carries is a message, judged
    # as one (`messages`). Such a line the file has more or less often than before changes what they see.
    failure = patterns.get('failure_contract', ())
    old_failures, new_failures = (Counter(_without_messages(patterns, line) for line in lines if _matches(failure, [line]))
                                  for lines in (old_lines, new_lines))
    failing, unfailing = new_failures - old_failures, old_failures - new_failures
    definitions = patterns['definitions']
    old_definitions = set(_definitions(definitions, old_lines))
    from ..ci_check import TEST_PATH
    production = not (exempt_conditions or new_file or TEST_PATH.search(hunks[0]['path']))
    new_inside = _new_definition_lines(old_lines, new_lines, definitions) if production else {}
    openings = (_openings(old_lines, definitions), _openings(new_lines, definitions)) if production else None
    # A word the helper's path or existing text uses names its scope; any other word in a new member's name is new.
    helper = not exempt and any(fnmatch.fnmatchcase(hunks[0]['path'], glob) or fnmatch.fnmatchcase('/' + hunks[0]['path'], glob)
                                for glob in patterns.get('helper_files', ()))
    scope = identifier_words(hunks[0]['path'] + '\n' + (before or '')) if helper else set()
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
            new_file, _matches(patterns.get('registrations', ()), added), _matches(patterns.get('global_handlers', ()), added),
            not DOCUMENT_FILE.search(hunk['path']) and _matches(patterns.get('project_shapes', ()), added)))
            if present]
        added_texts = {line.strip() for line in hunk['added']}
        gone = [line for line in hunk['removed'] if line.strip() not in added_texts]
        hunk['comments'] = _comments(patterns, hunk['path'], added, gone, new_lines)
        # Comment lines, a block comment's continuation lines (* ...) included, are judged as comments, not as code held
        # in a string.
        syntax = _comment_syntax(patterns, hunk['path'])
        embedded = [] if exempt_conditions or LANGUAGE_FILE.search(hunk['path']) or MARKUP_FILE.search(hunk['path']) else [
            line.strip() for line in added if _matches(patterns.get('embedded_code', ()), [line])
            and not _matches(syntax, [line]) and not (syntax and line.lstrip().startswith('*'))]
        hunk['embedded_code'] = embedded if len(embedded) >= EMBEDDED_MIN_LINES else []
        names = [] if exempt else [_value_name(value_patterns, line) for line in added if _shape(line) not in shapes]
        hunk['new_values'] = sorted({name for name in names if name and name not in existing})
        # A member the hunk's removed lines already select, or a line the file already had, is no new condition.
        kept_members = _members(condition_patterns, hunk['removed'])
        new = {} if exempt_conditions else {
            member: spelled for member, spelled in _members(
                condition_patterns, [line for line in added if line.strip() not in old_texts]).items()
            if member not in kept_members}
        hunk['member_conditions'] = sorted(new)
        # Repeats are counted for enum members only: a plain string status or kind with no constant or helper is
        # compared inline wherever it is needed, while a typed member's set has a definition one list can sit beside.
        hunk['set_conditions'] = sorted(member for member, spelled in new.items() if spelled and not member.startswith("'"))
        hunk['defensive'] = [] if exempt_conditions else [
            line.strip() for line in added if line.strip() in appeared and _matches(patterns.get('defensive', ()), [line])]
        hunk['helper_names'] = {name: words for name, words in (
            (name, sorted(identifier_words(name) - scope))
            for name in (_definitions(definitions, added) if helper else ()) if name not in old_definitions) if words}
        hunk['changed_units'] = _changed_units(hunk, old_lines, new_lines, old_definitions, new_inside,
                                               openings) if production else []
        # Where the changed functions are declared now (1-based lines) and which of them the change removes: a search
        # that finds only these lines names no caller, and only a removal leaves a search with no current place.
        starts, rows = openings[1] if production else ([], [])
        hunk['unit_lines'] = sorted(starts[index] + 1 for index, (name, _) in enumerate(rows)
                                    if name in hunk['changed_units'])
        hunk['removed_units'] = sorted(set(hunk['changed_units']) - {name for name, _ in rows})
        hunk['failure_lines'] = [] if exempt_conditions or new_file else [
            line.strip() for lines, counted in ((hunk['removed'], unfailing), (hunk['added'], failing))
            for line in lines if _matches(failure, [line]) and _without_messages(patterns, line) in counted]
    return hunks


def identifier_words(name):
    """Lowercase words of an identifier or text token (FormatDateForAlerts, format_date, formatDate), each without a
    plural s, so the same word in a name and in a sentence compares equal."""
    words = re.findall(r'[A-Z]+(?![a-z])|[A-Z]?[a-z]+', name)
    return {_singular(word.lower()) for word in words if len(word) >= MIN_NAME_WORD}


def _singular(word):
    return word[:-1] if word.endswith('s') and not word.endswith('ss') else word


def diff_hunks(files, patterns, defined=None):
    """files: [(path, before or None, after or None)] -> every hunk with its categories, the values and member
    conditions it introduces and the new ones it repeats in several files. defined(names): those of the type names
    the project defines as enums (project_enums); the files' own definitions count either way."""
    result = []
    for path, before, after in sorted(files, key=lambda row: row[0]):
        result.extend(categorize(file_hunks(path, before, after), patterns, new_file=before is None,
                                 before=before, after=after))
    # A comment that only moved, within a file or to another one with the code it describes, is no new one.
    moved = Counter(line.strip() for hunk in result for line in hunk['removed']
                    if _matches(_comment_syntax(patterns, hunk['path']), [line]))
    for hunk in result:
        kept = []
        for line in hunk.get('comments') or []:
            if moved[line]:
                moved[line] -= 1
            else:
                kept.append(line)
        hunk['comments'] = kept

    def enums(names):
        own = enum_types([text for path, before, after in files if _enum_source(path) for text in (before, after)],
                         patterns) & names
        return own | (defined(names - own) if defined and names - own else set())
    return _duplicated(result, enums)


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
