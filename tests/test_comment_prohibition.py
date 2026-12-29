import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ase import ci_check
from ase.finish import finish
from ase.gates import GateService, source_snapshot
from ase.review import comments, justification
from ase.review.hunks import diff_hunks, load_patterns, patterns_from
from ase.store import Store
from ase.tasks import TaskService
from ase.workflow import WorkflowController

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / 'templates' / 'hooks' / 'pretooluse_guard.py'
PATTERNS = patterns_from('')


def found(path, before, after, patterns=PATTERNS):
    return [(row['line'], row['text']) for row in comments.added([(path, before, after)], patterns)[0]]


class LanguageSyntaxTests(unittest.TestCase):
    def test_every_comment_form_is_found(self):
        for path, text, expected in (
                ('src/a.py', 'x = 1  # after code\n', ['# after code']),
                ('src/a.py', 'def f():\n    """Docstring."""\n    return 1\n', ['"""Docstring."""']),
                ('src/a.py', 'x = 1\n# log(x)\n', ['# log(x)']),
                ('src/A.cs', 'int a = 1; // after code\n', ['// after code']),
                ('src/A.cs', '/// <summary>XML doc</summary>\nint A;\n', ['/// <summary>XML doc</summary>']),
                ('src/A.cs', 'int a;\n/* first\n   second */\n', ['/* first\n   second */']),
                ('web/a.ts', '/** JSDoc */\nexport const a = 1;\n', ['/** JSDoc */']),
                ('web/a.tsx', 'const L = () => (\n  <ul>{/* jsx */}</ul>\n);\n', ['/* jsx */']),
                ('web/a.html', '<ul><!-- markup --></ul>\n', ['<!-- markup -->']),
                ('web/a.html', '<script>let a = 1; // script</script>\n', ['// script']),
                ('web/A.vue', '<template><p/></template>\n<style lang="scss">// style</style>\n', ['// style']),
                ('Views/A.cshtml', '@* razor *@\n@{ var a = 1; // block\n}\n', ['@* razor *@', '// block']),
                ('src/App.csproj', '<Project>\n  <!-- build -->\n</Project>\n', ['<!-- build -->']),
                ('ui/Main.xaml', '<Grid>\n  <!-- layout -->\n</Grid>\n', ['<!-- layout -->']),
                ('db/a.sql', "SELECT 1; -- line\n/* block /* nested */ */\n", ['-- line', '/* block /* nested */ */']),
                ('views/a.j2', '<p>{# jinja #}</p>\n', ['{# jinja #}']),
                ('views/a.hbs', '{{!-- handlebars --}}{{! short }}\n', ['{{!-- handlebars --}}', '{{! short }}']),
                ('views/a.erb', '<%# erb %>\n', ['<%# erb %>']),
                ('views/a.tmpl', '{{/* go */}}\n', ['{{/* go */}}']),
                ('views/a.blade.php', '{{-- blade --}}\n', ['{{-- blade --}}']),
                ('scripts/a.sh', 'echo a # shell\n', ['# shell']),
                ('scripts/a.ps1', '$a = 1 # ps\n<# block #>\n', ['# ps', '<# block #>']),
                ('lib/a.rb', 'items << item # ruby\n=begin\nblock\n=end\n', ['# ruby', '=begin\nblock\n=end'])):
            with self.subTest(path=path, text=text):
                self.assertEqual([row[5] for row in comments.comments(path, text)], expected)

    def test_strings_urls_regular_expressions_and_template_literals_are_code(self):
        for path, text in (
                ('src/a.py', 'url = "https://example.test/a#b"\ns = "# not a comment"\nq = """\n# text\n"""\n'),
                ('scripts/a.py', '#!/usr/bin/env python3\nprint(1)\n'),
                ('src/A.cs', 'var u = "http://example.test"; var p = @"c:\\\\// x"""; var i = $"{a} // no";\n#region R\n#endregion\n'),
                ('web/a.ts', 'const r = /https?:\\/\\//g;\nconst t = `a // ${b} /* c */`;\nconst d = a / b / c;\n'),
                ('web/a.tsx', 'const L = () => <a href="http://x.test">Visit http://x.test</a>;\n'),
                ('src/a.go', 'var s = `// raw`\nvar u = "http://x"\n'),
                ('src/a.rs', "fn f<'a>(x: &'a str) -> &'a str { x }\nlet s = r#\"// raw\"#;\n"),
                ('db/a.sql', "SELECT '--not', \"a--b\" FROM t;\n"),
                ('scripts/a.sh', 'echo $# ${#a} a#b\ncat <<EOF\n# heredoc text\nEOF\n'),
                ('web/a.css', 'a { background: url(http://example.test/a.png); }\n'),
                ('web/a.scss', 'a { background: url(http://example.test/a.png); }\n'),
                ('views/a.j2', '<p>{{ "{# no #}" }}</p>\n'),
                ('web/a.html', '<a href="http://example.test">http://example.test</a>\n'),
                ('Views/A.cshtml', '<p>http://example.test</p>\n@{ var s = "// no"; }\n')):
            with self.subTest(path=path):
                self.assertEqual(comments.comments(path, text), [])

    def test_misreads_found_in_review_no_longer_hide_later_comments(self):
        for path, text, expected in (
                ('web/a.tsx', 'const el = <b>x</b>; // note\n', ['// note']),
                ('web/a.jsx', 'return <li>{x}</li>; // row\n', ['// row']),
                ('web/a.ts', 'f({a: 1}/2); // x\n', ['// x']),
                ('web/a.ts', 'let x = a++ / 2; // after increment\n', ['// after increment']),
                ('web/a.ts', 'const f = s => /x/.test(s); // after arrow\n', ['// after arrow']),
                ('scripts/a.sh', 'x=$((1 << n))\n# after shift\n', ['# after shift']),
                ('scripts/a.sh', 'cat <<< hello\n# after here-string\n', ['# after here-string']),
                ('src/A.cs', 'var s = """"\n// inside a raw string """ still\n"""";\nint a; // after\n', ['// after']),
                ('views/a.ejs', '<% // ejs code %><%= x %>\n', ['// ejs code']),
                ('views/a.erb', '<% x = 1 # erb code %>\n', ['# erb code']),
                ('views/a.blade.php', '@php\n$a = 1; // blade php\n@endphp\n', ['// blade php']),
                ('views/a.liquid', '{% COMMENT %}x{% ENDCOMMENT %}\n', ['{% COMMENT %}x{% ENDCOMMENT %}']),
                ('templates/orders.html', '<p>{# django #}</p>{% comment %}x{% endcomment %}{{!isOpen}}\n',
                 ['{# django #}', '{% comment %}x{% endcomment %}']),
                ('templates/help.html', '<p>Use {#id} syntax</p>\n<!-- after -->\n', ['<!-- after -->']),
                ('bin/run', '#!/usr/bin/env python3\nx = 1  # script\n', ['# script']),
                ('Dockerfile', 'FROM base\n# build note\nRUN echo "#"\n', ['# build note']),
                ('src/a.pyi', 'x: int  # stub\n', ['# stub']),
                ('src/k.cu', 'int a; // kernel\n', ['// kernel']),
                ('build.gradle', "repositories { maven { url 'https://jitpack.io' } } // gradle\n", ['// gradle']),
                ('Jenkinsfile', "sh 'curl http://example.test/x' // step\n", ['// step']),
                ('Rakefile', 'task :a # rake\n', ['# rake']), ('Jenkinsfile', 'pipeline { } // pipeline\n', ['// pipeline']),
                ('CMakeLists.txt', 'project(a) # cmake\n', ['# cmake']), ('.bashrc', 'alias a=b # shell\n', ['# shell'])):
            with self.subTest(path=path, text=text):
                self.assertEqual([row[5] for row in comments.comments(path, text)], expected)
        self.assertEqual(found('src/a.py', 'x = 1\n', 'x = 1  #! not a shebang\n'), [(1, '#! not a shebang')])

    def test_code_inside_an_interpolated_string_is_read_as_code(self):
        for path, text, expected in (
                ('src/A.cs', 'return $"{(s ? "https://" : "http://")}{h}"; // after\n', ['// after']),
                ('src/A.cs', 'var a = $"{string.Join("//", h)}{h.Replace("/", "//")}";\nint b; // after\n', ['// after']),
                ('src/A.cs', 'var a = $"{{ // {{{b}}} // }}"; // after\n', ['// after']),
                ('src/A.cs', 'var a = $"{t:HH:mm} // {d:dd//MM} {d:yyyy\\"-\\"MM} {n,5:N0}"; // after\n', ['// after']),
                ('src/A.cs', 'var a = $"{(b ? c : d)}{e switch { 1 => "}//", _ => "{" }}{f(\'"\', \':\')} // t"; // after\n',
                 ['// after']),
                ('src/A.cs', 'var a = $"{$"{b["//"]} // t"} // t"; // after\n', ['// after']),
                ('src/A.cs', 'var a = $"{b /* inside */} // t"; // after\n', ['/* inside */', '// after']),
                ('src/A.cs', 'var a = $"{b} // t\\" // t"; // after\n', ['// after']),
                ('src/A.cs', 'var a = $@"c:\\{b["//"]}\\"; // after\n', ['// after']),
                ('src/A.cs', 'var a = @$"""// t"" {b("//")}\n// t {{\n"; // after\n', ['// after']),
                ('src/A.cs', 'var a = $"""{b("//")} "// t" {c:HH:mm}"""; // after\n', ['// after']),
                ('src/A.cs', 'var a = $$"""\n{ "u": "{{{b("}//")}}}" } // t\n""";\nint c; // after\n', ['// after']),
                ('src/A.cs', 'var a = $$$""""\n{{ """ // t {{{b(@"\\")}}}\n""""; // after\n', ['// after']),
                ('src/A.cs', 'var a = $"open {b}\n// next\n', ['// next']),
                ('src/A.cs', 'var a = $"open {b\n// next\n', ['// next']),
                ('src/A.cs', 'var a = $@"open {b}\n// t\n', []),
                ('Views/A.cshtml', '@{ var a = $"{(s ? "https://" : "//")}"; // after\n}\n', ['// after']),
                ('src/a.kt', 'val a = "${if (s) "https://" else "http://"}x" // after\n', ['// after']),
                ('src/a.kts', 'val a = "\\${ // t $b // t" // after\n', ['// after']),
                ('src/a.kt', 'val a = "${run { b("}//") }} // t ${\'"\'} $" // after\n', ['// after']),
                ('src/a.kt', 'val a = "${b /* inside */} // t" // after\n', ['/* inside */', '// after']),
                ('Jenkinsfile', 'sh "curl ${p.TLS ? "https://" : "http://"}${host}" // after\n', ['// after']),
                ('build.gradle', "a = '${ // t' // after\n", ['// after']),
                ('src/a.scala', 'val a = s"${if (b) "https://" else "http://"}$c" // after\n', ['// after']),
                ('src/a.kt', 'val a = """\n// t ${b("""//""", "//")} \\""" // after\n', ['// after']),
                ('src/a.kt', 'val a = """say "// t"""" // after\n', ['// after']),
                ('src/a.kt', 'val a = $$"""{"$ref": "${ // t", $${b("//")}}""" // after\n', ['// after']),
                ('src/a.kt', 'val a = "open ${b}\n// next\n', ['// next']),
                ('src/A.java', 'var a = "${"; // after\n', ['// after'])):
            with self.subTest(path=path, text=text):
                self.assertEqual([row[5] for row in comments.comments(path, text)], expected)

    def test_shell_escapes_and_command_substitutions_are_read_as_the_shell_reads_them(self):
        for path, text, expected in (
                ('scripts/a.sh', 'msg="$(git log -1 --format="%h # %s")" # after\n', ['# after']),
                ('scripts/a.sh', 'BODY="$(printf "Closes #%s" "$1")"\ntitle="$(echo "Fix #12 now")"\n', []),
                ('scripts/a.sh', 'a="$(b "$(c "d # t" \')\' \\))" "e # t") # t" # after\n', ['# after']),
                ('scripts/a.sh', 'a="$(\n  # inside )"\n  b "c # t"\n) # t" # after\n', ['# inside )"', '# after']),
                ('scripts/a.sh', 'a="$( (b; c) | d "e # t") # t \\$( # t" # after\n', ['# after']),
                ('scripts/a.sh', 'a="$(cat <<\'EOF\'\nit\'s "b ) # t\nEOF\n) # t" # after\n', ['# after']),
                ('scripts/a.sh', 'a="$((1 << n)) # t"\n# after\n', ['# after']),
                ('scripts/a.sh', 'a="$(echo ${b%%(*} "c # t")" # after\n', ['# after']),
                ('scripts/a.sh', "a=\"$(echo $'b\\'c' \"d # t\")\" # after\n", ['# after']),
                ('scripts/a.sh', "echo it\\'s fine\n# after\necho ok\n", ['# after']),
                ('scripts/a.sh', 'echo \\" # after\n', ['# after']),
                ('scripts/a.sh', "echo $'it\\'s # t' # after\n", ['# after']),
                ('scripts/a.sh', "echo 'a\\' # after\n", ['# after']),
                ('scripts/a.sh', 'echo a\\ #t \\;#t \\\\ # after\n', ['# after']),
                ('scripts/a.sh', 'echo a \\\n# after\n', ['# after']),
                ('scripts/a.sh', 'a="open $(b\n# inside\n', ['# inside']),
                ('scripts/a.sh', 'a="open\n# t\n', []),
                ('Dockerfile', 'RUN a="$(b "c # t")" && echo it\\\'s\n# after\n', ['# after']),
                ('scripts/a.ps1', '$x = "$(Get-Item "a # b")" # after\n', ['# after']),
                ('scripts/a.ps1', '$x = "$(f "$(g "a # t")" <# inside #>) # t `$( # t" # after\n', ['<# inside #>', '# after']),
                ('scripts/a.ps1', 'f `"a # after\nf a`;#t\nf "\\$(g "# t")\\" # last\n', ['# after', '# last']),
                ('scripts/a.ps1', 'f a ` # after\n', ['# after']),
                ('scripts/a.ps1', 'if ($a) {# one\n  $b = @{# two\n  }\n}#end if\n', ['# one', '# two', '#end if']),
                ('scripts/a.ps1', 'f --color=#fff "a{0}#b"\n', []),
                ('scripts/a.sh', 'cat <<\\EOF\n# text\nEOF\n# after\n', ['# after']),
                ('Makefile', 'all:\n\t@echo "$(if $(CI),it\'s CI,local)"\n# after\nb:\n\t@echo it\\\'s\n', ['# after']),
                ('Makefile', 'OUT = C:\\build\\ # after\nA = \\# t\n', ['# after']),
                ('Makefile', 'v:\n\t@v="$$(awk -F\'"\' \'/v/\' setup.py)"; echo $$v\n# after\nb:\n\t@echo it\\\'s\n', ['# after']),
                ('Makefile', 'd:\n\t@echo "$$(date "+%Y # %m")"\n', []),
                ('lib/a.pl', 'my $r = \\"a # t"; # after\n', ['# after'])):
            with self.subTest(path=path, text=text):
                self.assertEqual([row[5] for row in comments.comments(path, text)], expected)

    def test_a_file_that_cannot_be_parsed_is_reported_never_passed(self):
        violations, limits = comments.added([('src/run.lua', 'a = 1\n', 'a = 1 -- note\n'),
                                             ('src/broken.py', 'x = 1\n', 'x = (\n# note\n')], PATTERNS)
        self.assertEqual(violations, [])
        self.assertEqual(len(limits), 2)
        self.assertIn('src/broken.py: comments not checked (not valid Python', limits[0])
        self.assertIn('src/run.lua: comments not checked', limits[1])
        self.assertEqual(comments.added([('docs/a.md', 'a\n', 'a\n# b\n'), ('app.yaml', 'a: 1\n', 'a: 1 # b\n')], PATTERNS),
                         ([], []))
        _, limits = comments.added([('res/layout.xml', '<a/>\n', '<a/><!-- b -->\n'), ('api/a.graphql', 'a\n', 'a # b\n'),
                                    ('nb/a.ipynb', '{}\n', '{"cells": []}\n')], PATTERNS)
        self.assertEqual([row.split(':')[0] for row in limits], ['api/a.graphql', 'nb/a.ipynb', 'res/layout.xml'])
        for path, opening in (('src/a.cs', '$"{'), ('src/a.kt', '"${'), ('scripts/a.sh', '"$('), ('web/a.ts', '`${')):
            with self.subTest(path=path):
                self.assertEqual(comments.added([(path, None, opening * 5000)], PATTERNS),
                                 ([], [path + ': comments not checked (strings nested too deeply)']))

    def test_a_large_file_is_read_in_linear_time(self):
        import time
        started = time.monotonic()
        for path, text in (('web/big.ts', 'const a = b / c; const r = /x/g; ' * 10000 + '\n// last\n'),
                           ('scripts/big.sh', 'x=$((a << b))\n' * 20000 + '// last\n# last\n'),
                           ('scripts/wide.sh', 'x="$((a << b)) $(c "d")"\n' * 20000 + '# last\n'),
                           ('src/big.cs', 'var a = $"{b:c}{{"; ' * 10000 + '$' * 200000 + '\n// last\n'),
                           ('src/big.kt', 'val a = "${b}$"; ' * 10000 + '$' * 200000 + '\n// last\n'),
                           ('views/big.blade.php', '@php\n$a = 1;\n@endphp\n' * 20000 + '{{-- last --}}\n')):
            self.assertIn('last', comments.comments(path, text)[-1][5])
        self.assertLess(time.monotonic() - started, 20)


class AddedCommentTests(unittest.TestCase):
    def test_separate_line_and_after_code_are_new(self):
        self.assertEqual(found('src/o.py', 'def t(o):\n    return sum(o)\n', 'def t(o):\n    # open only\n    return sum(o)\n'),
                         [(2, '# open only')])
        self.assertEqual(found('src/o.py', 'def t(o):\n    return sum(o)\n', 'def t(o):\n    return sum(o)  # open only\n'),
                         [(2, '# open only')])

    def test_replacing_an_unrelated_comment_with_the_same_count_is_new(self):
        before = 'def t(o):\n    # legacy path, remove after migration\n    x = 1\n    return sum(o)\n'
        after = 'def t(o):\n    x = 1\n    # calls the billing API first\n    return sum(o)\n'
        self.assertEqual(found('src/o.py', before, after), [(3, '# calls the billing API first')])
        before = 'def t(o):\n    # legacy path\n    return a(o)\n'
        after = 'def t(o):\n    # retries the billing API twice\n    return b(o)\n'
        self.assertEqual(found('src/o.py', before, after), [(2, '# retries the billing API twice')])

    def test_a_rewrite_with_the_same_delimiters_is_a_new_comment(self):
        for path, old, new in (('src/A.cs', '/* old */', '/* why */'), ('web/a.ts', '// a', '// b'),
                               ('src/A.cs', '/// <summary>Gets the total.</summary>', '/// <summary>Retries the billing API twice.</summary>'),
                               ('web/a.html', '<!-- header -->', '<!-- retry loop -->'), ('views/a.j2', '{# nav #}', '{# why #}')):
            with self.subTest(path=path, new=new):
                self.assertEqual(found(path, old + '\nfoo();\n', new + '\nbar();\n'), [(1, new)])
        self.assertEqual(found('src/a.py', 'def t():\n    """Return the total."""\n    return 1\n',
                               'def t():\n    """Retries twice."""\n    return 2\n'), [(2, '"""Retries twice."""')])

    def test_kept_moved_and_shortened_comments_are_not_new_but_a_gained_word_is(self):
        method = 'def a():\n    # explains a\n    return 1\n'
        self.assertEqual(found('src/o.py', 'x = 1  # rate\n', 'x = 2  # rate\n'), [])
        self.assertEqual(found('src/o.py', 'x = 1  # Tax Rate.\n', 'x = 2  # rate\n'), [])
        self.assertEqual(found('src/o.py', 'x = 1  # rate\n', 'x = 2  # tax rate\n'), [(1, '# tax rate')])
        self.assertEqual(found('src/o.py', '# legacy path\nx = 1\n', '# legacy route\nx = 2\n'), [(1, '# legacy route')])
        self.assertEqual(found('src/o.py', method, 'if True:\n' + ''.join('    ' + line + '\n' for line in method.splitlines())), [])
        self.assertEqual(comments.added([('src/a.py', method + 'b = 2\n', 'b = 2\n'), ('src/b.py', None, method)], PATTERNS),
                         ([], []))

    def test_an_edit_keeps_the_order_of_the_words_it_keeps_and_sees_every_word(self):
        for path, before, after in (
                ('src/a.py', 'x = 1  # rate\n', 'x = 2  # rate <applies to invoices after the 2027 change>\n'),
                ('src/a.py', '# legacy path\nx = 1\n', '# <retries the billing API twice>\nx = 2\n'),
                ('src/A.cs', '/// <summary>Total.</summary>\nint T;\n', '/// <summary see="retries twice">Total.</summary>\nint T;\n'),
                ('src/a.py', '# returns List<Invoice>\nx = 1\n', '# returns List<Payment>\nx = 2\n'),
                ('src/a.py', 'def total(items):\n    """Return the total of the items. If the cache is warm, the total is read from '
                             'it; otherwise it is computed and not stored."""\n    return 1\n',
                 'def count(items):\n    # the cache is not read; it is stored\n    return 1\n')):
            with self.subTest(after=after):
                self.assertEqual(len(found(path, before, after)), 1)

    def test_a_reflowed_run_of_line_comments_and_unicode_spellings_are_edits(self):
        for path, before, after in (
                ('src/a.py', '# This function computes the total of all\n# invoices in the batch.\nx = 1\n',
                 '# This function computes the total of\n# invoices in the batch.\nx = 2\n'),
                ('src/a.py', '# a b c d\nx = 1\n', '# a b\n# c d\nx = 2\n'),
                ('src/a.py', '# a b\n# c d\nx = 1\n', '# a b c d\nx = 2\n'),
                ('web/a.ts', '// Sums the items and\n// rounds the total.\nlet a = 1;\n', '// Sums the items\n// and rounds the total.\nlet a = 2;\n'),
                ('src/A.cs', '/// Sums the items and\n/// rounds the total.\nint a;\n', '/// Sums the items\n/// and rounds the total.\nint b;\n'),
                ('src/a.py', '# caf\u00e9 total\nx = 1\n', '# cafe\u0301\nx = 2\n'),
                ('src/a.py', '# Stra\u00dfe name\nx = 1\n', '# STRASSE\nx = 2\n')):
            with self.subTest(after=after):
                self.assertEqual(found(path, before, after), [])
        self.assertEqual(found('src/a.py', '# a b\n# c d\nx = 1\n', '# a b c\n# d e\nx = 2\n'), [(2, '# d e')])
        self.assertEqual(found('src/a.py', '# This function computes the total of all\n# invoices in the current period.\nx = 1\n',
                               '# This function computes the total of all\ntotal = 0\n# This function computes the invoices\nx = 1\n'),
                         [(3, '# This function computes the invoices')])
        self.assertEqual(found('web/a.ts', 'a();\nb();\n', '/*\na();\nb();\n*/\n'), [(1, '/*')])
        self.assertEqual(found('src/a.py', 'x = 1\n', 'x = 1\n# ---\n'), [(2, '# ---')])
        self.assertEqual(found('src/a.py', 'x = 1  # rate\n', 'x = 2  # rate\n# rate\n'), [(2, '# rate')])
        self.assertEqual(found('web/a.ts', '// a\nb();\n', '/* a\nb();\n*/\n'), [(1, '/* a')])
        doc = 'def f():\n    """Sums the invoices of the period."""\n    return 1\n'
        copy = 'def g():\n    """Sums the invoices of the period."""\n    return 2\n\n\n'
        self.assertEqual(found('src/a.py', doc, copy + doc), [(2, '"""Sums the invoices of the period."""')])
        self.assertEqual(found('web/a.ts', 'f(); // retries twice\n', '// retries twice\nf(); // retries twice\n'),
                         [(1, '// retries twice')])
        self.assertEqual(found('src/a.c', '\f\n// sum\n// beta rate tax sum\nint b;\nh(1);\n',
                               '\f\n// sum\nf(); // total\nint b;\nh(1);\n'), [(3, '// total')])
        self.assertEqual(found('web/a.ts', 'x();\n}; // keeps state\ny();\n', 'x();\n/*\n}; // keeps state\n*/\ny();\n'),
                         [(2, '/*')])
        self.assertEqual(found('web/a.ts', 'f();\n// alpha beta gamma\ng();\n',
                               '// alpha beta gamma\nf();\n/*\n// alpha beta gamma\n*/\ng();\n'), [(3, '/*')])
        self.assertEqual(found('web/a.ts', 'f();\n// alpha beta gamma\ng();\n', 'f();\n/*\n// alpha beta gamma\n*/\ng();\n'), [])
        self.assertEqual(found('src/a.py', '# sums the invoice totals\n# sums each row of the invoice table quickly\nx = 1\n',
                               '# sums the invoice\n# sums invoice totals\nx = 2\n'), [(2, '# sums invoice totals')])
        self.assertEqual(comments.added([('src/a.py', '# rounds a b\n# keeps the cache warm\nx = 1\n', '# rounds a\nx = 1\n'),
                                         ('src/b.py', 'y = 1\n', 'y = 1\n# keeps the cache warm\n')], PATTERNS), ([], []))
        many = 1200
        started = time.monotonic()
        self.assertEqual(found('src/a.py', ''.join(f'# comment {i} keeps words\n' for i in range(many)) + 'x = 1\n',
                               ''.join(f'# comment {i} keeps\n' for i in range(many)) + 'x = 2\n'), [])
        self.assertLess(time.monotonic() - started, 10)

    def test_an_edit_inside_a_block_comment_is_an_edit_wherever_it_starts(self):
        jsdoc = '/**\n * Returns the total.\n * @param items the items\n */\nfunction t(items) {}\n'
        self.assertEqual(found('web/t.ts', jsdoc, jsdoc.replace(' the items\n', '\n')), [])
        self.assertEqual(found('web/t.ts', jsdoc, jsdoc.replace('the items\n', 'the items to sum\n')), [(1, '/**')])
        doc = 'def t():\n    """Return the total.\n\n    Uses the old cache.\n    Rounds to cents.\n    """\n    return 1\n'
        self.assertEqual(found('src/t.py', doc, doc.replace('    Uses the old cache.\n', '')), [])
        self.assertEqual(found('src/t.py', doc, doc.replace('    Rounds to cents.\n', '    ---\n    Rounds to cents.\n')), [])
        self.assertEqual(found('src/t.py', doc, doc.replace('    return 1\n', '    # why\n    return 1\n')), [(7, '# why')])
        grown = doc.replace('    Rounds to cents.\n', '    Rounds to cents.\n    Retries the billing API twice when it times out.\n')
        self.assertEqual(found('src/t.py', doc, grown), [(2, '"""Return the total.')])
        wrapped = 'a();\n// keeps the cache warm\nb();\n'
        self.assertEqual(found('web/t.ts', wrapped, '/* a();\n// keeps the cache warm\nb(); */\n'), [(1, '/* a();')])

    def test_a_comment_the_base_already_has_is_restored_not_added(self):
        kept = 'def t():\n    # explains t\n    return 1\n'
        bare = 'def t():\n    return 1\n'
        origin = lambda: ([], {'src/t.py': kept})
        self.assertEqual(comments.added([('src/t.py', bare, kept)], PATTERNS, origin), ([], []))
        self.assertEqual(comments.added([('src/t.py', bare, kept)], PATTERNS, lambda: ([], {}))[0][0]['line'], 2)
        violations, _ = comments.added([('src/t.py', bare, kept + 'x = 1  # new\n')], PATTERNS, origin)
        self.assertEqual([(row['line'], row['text']) for row in violations], [(4, '# new')])
        twice = 'def t():\n    # explains t\n    # explains t\n    return 1\n'
        self.assertEqual(len(comments.added([('src/t.py', bare, twice)], PATTERNS, origin)[0]), 1)

    def test_a_step_adds_what_the_base_comparison_counts_more_of(self):
        base = 'def f():\n    # keeps the cache warm\n    return 1\n'
        shortened = base.replace(' warm', '')
        both = 'def f():\n    # keeps the cache\n    # keeps the cache warm\n    return 1\n'
        violations, _ = comments.added([('src/f.py', shortened, both)], PATTERNS, lambda: ([], {'src/f.py': base}))
        self.assertEqual([(row['line'], row['text']) for row in violations], [(2, '# keeps the cache')])
        step = [('src/a.py', 'x = 1\n', 'x = 1  # rounds to whole cents\n')]
        moved = 'y = 2  # rounds to whole cents\n'
        origins = {'src/a.py': 'x = 1  # rounds to whole cents\n', 'src/b.py': 'y = 2\n'}
        violations, _ = comments.added(step, PATTERNS, lambda: ([('src/b.py', moved, moved)], origins))
        self.assertEqual([(row['path'], row['line']) for row in violations], [('src/b.py', 1)])
        self.assertEqual(comments.added(step, PATTERNS, lambda: ([], origins)), ([], []))

    def test_a_base_the_rule_cannot_read_leaves_the_step_result(self):
        step = [('src/a.py', 'x = 1\n', 'x = 1  # rounds to whole cents\n')]
        moved = 'y = 2  # rounds to whole cents\n'
        for context, origins in (([], {'src/a.py': 's = """unterminated\n'}), ([], {}),
                                 ([('src/b.py', moved, moved)], {'src/a.py': 'x = 1  # rounds to whole cents\n',
                                                                 'src/b.py': 's = """unterminated\n'}),
                                 ([('src/b.py', moved, moved)], {'src/a.py': 'x = 1  # rounds to whole cents\n'})):
            with self.subTest(origins=origins):
                violations, _ = comments.added(step, PATTERNS, lambda: (context, origins))
                self.assertEqual([(row['path'], row['line']) for row in violations], [('src/a.py', 1)])
        calls = []
        self.assertEqual(comments.added([('src/a.py', 'x = 1\n', 'x = 2\n')], PATTERNS, lambda: calls.append(1)), ([], []))
        self.assertEqual(calls, [])

    def test_a_new_file_is_checked_and_a_new_generated_file_is_a_limit(self):
        self.assertEqual(found('src/new.py', None, 'def a():\n    return 1  # one\n'), [(2, '# one')])
        violations, limits = comments.added([('src/gen.py', None, '# @generated\n# tool output\nx = 1\n')], PATTERNS)
        self.assertEqual((violations, limits), ([], ['src/gen.py: comments not checked (a new file marked as generated)']))

    def test_a_generator_marker_added_to_a_hand_written_file_exempts_nothing(self):
        self.assertEqual(found('src/o.py', 'def t(o):\n    return sum(o)\n',
                               '# @generated\ndef t(o):\n    # open only\n    return sum(o)\n'),
                         [(1, '# @generated'), (3, '# open only')])
        self.assertEqual(found('src/o.py', '# @generated\nx = 1\n', '# @generated\nx = 2  # tool\n'), [])
        self.assertEqual(found('src/Migrations/0001_init.cs', None, '// <auto-generated />\nclass A { }\n'), [])

    def test_the_project_rules_exempt_directives_test_markers_and_switched_off_families(self):
        self.assertEqual(found('web/a.ts', 'let a = 1;\n', 'let a = 1; // eslint-disable-line no-console\n'), [])
        self.assertEqual(found('src/a.py', 'x = 1\n', 'x = f()  # type: ignore\n'), [])
        self.assertEqual(found('tests/test_a.py', 'def test_a():\n    pass\n',
                               'def test_a():\n    # Arrange\n    a = 1\n    # Assert\n    assert a\n'), [])
        self.assertEqual(found('src/a.py', 'x = 1\n', 'x = 1\n# Arrange\n'), [(2, '# Arrange')])
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / '.devframework').mkdir()
            (Path(folder) / '.devframework' / 'config.toml').write_text('[change_justification]\nhash_comments = []\n',
                                                                        encoding='utf-8')
            patterns = load_patterns(folder)
        self.assertEqual(found('src/a.py', 'x = 1\n', 'x = 1  # off\n"""doc"""\n', patterns), [])
        self.assertEqual(found('web/a.ts', 'let a = 1;\n', 'let a = 1; // on\n', patterns), [(1, '// on')])

    def test_a_declared_clone_is_judged_by_the_rules_of_its_workspace(self):
        from ase.project_local import config_bytes
        repository = Repository(self)
        config = repository.root / '.devframework' / 'config.toml'
        config.parent.mkdir()
        for declared, expected in (('', 1), ('repositories = ["work"]\n', 0),
                                   *([('repositories = ["Work"]\n', 0)] if os.name == 'nt' else [])):
            with self.subTest(declared=declared):
                config.write_text(config_bytes(['claude']).decode() + declared + '[change_justification]\nhash_comments = []\n',
                                  encoding='utf-8')
                repository.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b  # sum\n')
                self.assertEqual(len(repository.violations('worktree')), expected)
        inside = repository.path / 'vendor'
        inside.mkdir()
        repository.git('init', '-q', cwd=inside)
        self.assertNotEqual(ci_check.comment_patterns(inside, 'HEAD')['hash_comments'], [])

    def test_the_rules_version_names_what_judged_a_result(self):
        changed = {**PATTERNS, 'comment_directives': [*PATTERNS['comment_directives'], r'^\s*#\s*license\b']}
        self.assertNotEqual(comments.rules_version(PATTERNS), comments.rules_version(changed))
        self.assertEqual(comments.rules_version(PATTERNS), comments.rules_version(patterns_from('')))

    def test_an_approval_of_another_check_does_not_lift_the_rule(self):
        hunk, = diff_hunks([('src/o.py', 'def t(o):\n    return sum(o)\n', 'def t(o):\n    # open only\n    return sum(o)\n')],
                           PATTERNS)
        entry = {'hunk': hunk['id'], 'reason': 'implements:R1', 'why': 'w',
                 'owner_approval': {'ref': 'chat:owner', 'quote': 'Yes, members may open it.'}}
        intent = {'problem': 'p', 'requirements': [{'id': 'R1', 'text': 'r'}], 'unchanged': []}
        self.assertNotIn('comment', ' '.join(justification.entry_problems(None, intent, {hunk['id']: entry}, hunk)))
        self.assertEqual(found('src/o.py', 'def t(o):\n    return sum(o)\n',
                               'def t(o):\n    # open only\n    return sum(o)\n'), [(2, '# open only')])


class Repository:
    def __init__(self, test):
        self.root = Path(tempfile.mkdtemp(prefix='ase-comments-'))
        test.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.remote, self.path = self.root / 'remote.git', self.root / 'work'
        self.path.mkdir()
        self.git('init', '-q', '--bare', str(self.remote), cwd=self.root)
        for args in (('init', '-q', '-b', 'main'), ('config', 'user.email', 'dev@example.invalid'),
                     ('config', 'user.name', 'dev'), ('config', 'core.autocrlf', 'false'),
                     ('remote', 'add', 'origin', str(self.remote))):
            self.git(*args)
        self.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b\n')
        self.write('tests/test_app.py', 'def test_add():\n    assert True\n')
        self.commit('base')
        self.git('push', '-q', 'origin', 'main')
        self.git('fetch', '-q', 'origin')
        self.git('checkout', '-q', '-b', 'feature')

    def git(self, *args, cwd=None):
        done = subprocess.run(['git', '-C', str(cwd or self.path), *args], capture_output=True, text=True)
        if done.returncode:
            raise AssertionError(done.stdout + done.stderr)
        return done.stdout

    def write(self, rel, text):
        target = self.path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8', newline='\n')

    def commit(self, message):
        self.git('add', '-A')
        self.git('commit', '-q', '-m', message)

    def violations(self, *stages):
        found, _ = ci_check.comment_violations(self.path, self.git('merge-base', 'origin/main', 'HEAD').strip(), stages,
                                               ci_check.comment_patterns(self.path, 'origin/main'))
        return [(row['stage'], row['path'], row['line'], row['text']) for row in found]


def guard(event, *flags):
    done = subprocess.run([sys.executable, str(GUARD), '--framework', str(ROOT), *(flags or ('--comments',))],
                          input=json.dumps(event).encode('utf-8'),
                          capture_output=True, timeout=120)
    if done.returncode:
        raise AssertionError(done.stderr.decode('utf-8', 'replace'))
    text = done.stdout.decode('utf-8').strip()
    if not text:
        return None, ''
    value = json.loads(text)
    if 'hookSpecificOutput' in value:
        return value['hookSpecificOutput']['permissionDecision'], value['hookSpecificOutput']['permissionDecisionReason']
    return 'warn', value['systemMessage']


@unittest.skipUnless(shutil.which('git'), 'git required')
class StageTests(unittest.TestCase):
    def setUp(self):
        self.repo = Repository(self)

    def test_a_comment_in_an_earlier_commit_fails_ci_check_while_the_last_commit_is_clean(self):
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b  # sum\n')
        self.repo.commit('comment')
        self.repo.write('tests/test_app.py', 'def test_add():\n    assert 1 + 1 == 2\n')
        self.repo.commit('clean last commit')
        result = ci_check.run(self.repo.path, 'origin/main')
        self.assertEqual(result['status'], 'FAIL')
        finding, = [row for row in result['findings'] if row['check'] == comments.RULE]
        self.assertEqual(finding['level'], 'FAIL')
        self.assertEqual([(row['path'], row['line'], row['text']) for row in finding['violations']], [('app.py', 3, '# sum')])
        self.assertIn('app.py:3: no_new_comments: # sum (remove this comment', ci_check.summary_text(result))

    def test_a_new_file_and_a_renamed_file_are_judged_by_their_content(self):
        self.repo.git('mv', 'app.py', 'calc.py')
        self.repo.write('notes.ts', 'export const a = 1; /** doc */\n')
        self.repo.commit('rename and new file')
        self.assertEqual(self.repo.violations('commit'), [('commit', 'notes.ts', 1, '/** doc */')])

    def test_staged_unstaged_and_new_files_are_each_judged_at_their_stage(self):
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b  # staged\n')
        self.repo.git('add', 'app.py')
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b  # staged\nZERO = 0  # unstaged\n')
        self.repo.write('extra.py', 'X = 1  # new file\n')
        self.assertEqual(self.repo.violations('commit'), [])
        self.assertEqual(self.repo.violations('index', 'worktree', 'untracked'), [
            ('index', 'app.py', 3, '# staged'), ('worktree', 'app.py', 4, '# unstaged'), ('untracked', 'extra.py', 1, '# new file')])

    def test_a_restored_comment_still_moved_elsewhere_is_a_second_copy(self):
        self.repo.write('app.py', 'def add(a, b):\n    return a + b\n')
        self.repo.write('calc.py', 'def add(a, b):\n    # adds two numbers\n    return a + b\n')
        self.repo.commit('move the function')
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b\n')
        self.assertEqual(self.repo.violations('worktree'), [('worktree', 'calc.py', 2, '# adds two numbers')])
        self.repo.write('calc.py', 'def add(a, b):\n    return a + b\n')
        self.assertEqual(self.repo.violations('worktree'), [])

    def test_a_branch_file_the_rule_cannot_read_keeps_the_step_result(self):
        self.repo.write('app.py', 'def add(a, b):\n    return a + b\n')
        (self.repo.path / 'legacy.py').write_bytes('NAME = "caf\xe9"\n# adds two numbers\n'.encode('latin-1'))
        self.repo.commit('move the comment into a legacy file')
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b\n')
        self.assertEqual(self.repo.violations('worktree'), [('worktree', 'app.py', 2, '# adds two numbers')])

    def test_a_marker_added_to_a_file_the_branch_wrote_exempts_nothing(self):
        self.repo.write('g.py', 'def g():\n    return 2\n')
        self.repo.commit('hand-written file')
        self.repo.write('g.py', '# @generated\ndef g():\n    # explains g\n    return 2\n')
        self.assertEqual(self.repo.violations('worktree'), [('worktree', 'g.py', 1, '# @generated'),
                                                            ('worktree', 'g.py', 3, '# explains g')])

    def test_the_base_is_read_only_when_a_step_adds_a_comment(self):
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return b + a\n')
        merge_base = self.repo.git('merge-base', 'origin/main', 'HEAD').strip()
        with patch.object(ci_check, '_blob', wraps=ci_check._blob) as blob:
            self.assertEqual(self.repo.violations('index', 'worktree', 'untracked'), [])
        self.assertEqual([call for call in blob.call_args_list if call.args[1] == merge_base], [])

    def test_restoring_a_comment_an_earlier_commit_removed_is_not_new(self):
        self.repo.write('app.py', 'def add(a, b):\n    return a + b\n')
        self.repo.commit('drop the comment')
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b\n')
        self.assertEqual(self.repo.violations('index', 'worktree', 'untracked'), [])
        self.repo.git('add', 'app.py')
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b  # new\n')
        self.assertEqual(self.repo.violations('index', 'worktree', 'untracked'), [('worktree', 'app.py', 3, '# new')])

    def test_a_pass_is_bound_to_the_content_base_and_rules_it_judged(self):
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return b + a\n')
        self.repo.commit('clean')
        first = ci_check.run(self.repo.path, 'origin/main')
        self.assertEqual(first['status'], 'PASS', first['findings'])
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return b + a  # later\n')
        self.repo.commit('edited after the pass')
        second = ci_check.run(self.repo.path, 'origin/main')
        self.assertEqual(second['status'], 'FAIL')
        self.assertNotEqual(first['checked']['head'], second['checked']['head'])
        self.assertEqual(first['checked']['rules'], second['checked']['rules'])
        third = ci_check.run(self.repo.path, 'feature~1')
        self.assertEqual((third['status'], third['checked']['merge_base']), ('FAIL', self.repo.git('rev-parse', 'feature~1').strip()))

    def test_an_override_or_a_failure_of_another_check_does_not_switch_the_rule_off(self):
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b  # sum\n')
        self.repo.commit('comment')
        result = ci_check.run(self.repo.path, 'origin/main', max_lines=0, max_files=0, allow_large=True,
                              allow_test_removal=True, allow_test_skip=True, allow_protected=True)
        self.assertEqual([row['level'] for row in result['findings'] if row['check'] == comments.RULE], ['FAIL'])
        with patch.object(ci_check, '_diff_files', side_effect=ValueError('broken report')):
            result = ci_check.run(self.repo.path, 'origin/main')
        self.assertEqual({row['check'] for row in result['findings'] if row['level'] == 'FAIL'}, {comments.RULE, 'ci_check'})
        with patch.object(ci_check, 'comment_violations', side_effect=ValueError('lexer broke')):
            result = ci_check.run(self.repo.path, 'origin/main')
        self.assertEqual(result['status'], 'FAIL')
        self.assertIn('could not run: lexer broke', [row['message'] for row in result['findings']
                                                       if row['check'] == comments.RULE][0])

    def test_a_direct_push_is_outside_the_runtime_and_the_guard_denies_it(self):
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b  # sum\n')
        self.repo.commit('comment')
        decision, reason = guard({'tool_name': 'Bash', 'cwd': str(self.repo.path),
                                  'tool_input': {'command': 'git push origin feature'}})
        self.assertEqual(decision, None, 'without --ci-base the guard runs no ci-check')
        sys.path.insert(0, str(GUARD.parent))
        self.addCleanup(sys.path.remove, str(GUARD.parent))
        import pretooluse_guard
        decision = pretooluse_guard.check('git push origin feature', str(self.repo.path), 'origin/main', str(ROOT))
        self.assertEqual(decision[0], 'deny')
        self.assertIn('no_new_comments', decision[1])
        self.repo.git('push', '-q', 'origin', 'feature')
        self.assertIn('# sum', self.repo.git('show', 'feature:app.py', cwd=self.repo.remote))


@unittest.skipUnless(shutil.which('git'), 'git required')
class HookTests(unittest.TestCase):
    def setUp(self):
        self.repo = Repository(self)
        self.file = str(self.repo.path / 'app.py')

    def edit(self, old, new, tool='Edit', **extra):
        return guard({'tool_name': tool, 'cwd': str(self.repo.path),
                      'tool_input': {'file_path': self.file, 'old_string': old, 'new_string': new, **extra}})

    def patch(self, *lines):
        return guard({'tool_name': 'apply_patch', 'cwd': str(self.repo.path), 'turn_id': 't', 'tool_input': {
            'command': '\n'.join(['*** Begin Patch', *lines, '*** End Patch'])}}, '--comments', '--codex')

    def test_a_codex_patch_is_checked_before_the_write(self):
        self.repo.write('b.py', 'class A:\n    def run(self):\n        return 1\n\n\nclass B:\n    def run(self):\n        return 1\n')
        self.repo.write('c.py', 'TEXT = """\n*** Delete File: a.py\n"""\n')
        self.repo.write('d.py', 'X = """\nx = 1\n"""\nt = "a \u2014 b"\nx = 1\n')
        self.repo.write('tabs.py', 'def a():\n\tx = 1\n\ty = 2\n')
        self.repo.commit('classes')
        self.repo.write('draft.py', '# written by the user\nx = 1\n')
        for lines, expected in (
                (('*** Add File: n.py', '+# total', '+x = 1'), 'n.py:1: no_new_comments: # total'),
                (('*** Update File: app.py', '@@ def add(a, b):', '     # adds two numbers', '-    return a + b', '+    return a + b  # sum'),
                 'app.py:3: no_new_comments: # sum'),
                (('*** Update File: b.py', '@@ class B:', '     def run(self):', '-        return 1', '+        return 2  # two'),
                 'b.py:8: no_new_comments: # two'),
                (('*** Update File: b.py', '@@', '     def run(self):   ', '+        # first', '         return 1'),
                 'b.py:3: no_new_comments: # first'),
                (('*** Update File: b.py', '+# last',), 'b.py:9: no_new_comments: # last'),
                (('*** Update File: c.py', ' *** Delete File: a.py', ' """', '+# after'), 'c.py:4: no_new_comments: # after'),
                (('*** Update File: b.py', '@@ class B:', '@@     def run(self):', '-        return 1', '+        return 2  # two', ''),
                 'b.py:8: no_new_comments: # two'),
                (('*** Update File: b.py', '@@', '+x = 1  # tail', '@@', '-class A:', '+class C:'), 'b.py:9: no_new_comments: # tail'),
                (('*** Update File: b.py', '@@', '         return 1', '', '', '+# between', ' class B:'), 'b.py:6: no_new_comments: # between'),
                (('*** Update File: d.py', '@@', ' t = "a - b"', '+u = 1  # ascii'), 'd.py:5: no_new_comments: # ascii'),
                (('*** Update File: d.py', '@@', '-x = 1', '+x = 1  # end', '*** End of File'), 'd.py:5: no_new_comments: # end'),
                (('*** Delete File: c.py', ' *** Add File: n.py', '+x = 1  # added'), 'n.py:1: no_new_comments: # added'),
                (('*** Add File: copy.py', '+# adds two numbers', '*** Add File: n.py', '+# total'), 'n.py:1: no_new_comments: # total'),
                (('*** Update File: draft.py', '*** Move to: final.py', '-x = 1', '+x = 1  # more'), 'final.py:2: no_new_comments: # more'),
                (('*** Add File: ok.py', '+x = 1', '*** Update File: app.py', '-    return a + b', '+    return a + b  # sum'),
                 'app.py:3: no_new_comments: # sum')):
            with self.subTest(lines=lines):
                decision, reason = self.patch(*lines)
                self.assertEqual(decision, 'deny')
                self.assertIn(expected, reason)
        for lines in (('*** Add File: n.py', '+x = 1'), ('*** Delete File: b.py',),
                      ('*** Update File: app.py', '@@', '     # adds two numbers', '-    return a + b', '+    return b + a', '*** End of File'),
                      ('*** Update File: app.py', '-    # adds two numbers'),
                      ('*** Update File: app.py', '*** Move to: moved.py', '-    return a + b', '+    return b + a'),
                      ('*** Update File: draft.py', '*** Move to: final.py', '-x = 1', '+x = 2'),
                      ('*** Update File: tabs.py', '@@', ' def a():', '     x = 1', '-\ty = 2', '+\ty = 3'),
                      ('*** Update File: app.py', '-no such line', '+x = 1  # sum'), ('*** Update File: absent.py', '+# sum'),
                      ('*** Add File: notes.md', '+# Heading')):
            with self.subTest(lines=lines):
                self.assertEqual(self.patch(*lines), (None, ''))
        self.assertEqual(self.patch('*** Add File: copy.py', '+# adds two numbers')[0], 'warn')
        _, reason = self.patch('*** Add File: n.py', '+# total', '*** Add File: m.py', '+# sum')
        self.assertTrue('n.py:1' in reason and 'm.py:1' in reason, reason)

    def test_every_editing_tool_is_checked_before_the_write(self):
        decision, reason = self.edit('    return a + b', '    return a + b  # sum')
        self.assertEqual(decision, 'deny')
        self.assertIn('app.py:3: no_new_comments: # sum', reason)
        self.assertEqual(guard({'tool_name': 'Write', 'cwd': str(self.repo.path),
                                'tool_input': {'file_path': str(self.repo.path / 'n.ts'), 'content': '/** a */\nexport {};\n'}})[0],
                         'deny')
        self.assertEqual(guard({'tool_name': 'MultiEdit', 'cwd': str(self.repo.path), 'tool_input': {
            'file_path': self.file, 'edits': [{'old_string': 'a + b', 'new_string': 'b + a'},
                                              {'old_string': 'def add', 'new_string': '# helper\ndef add'}]}})[0], 'deny')
        notebook = self.repo.path / 'n.ipynb'
        notebook.write_text(json.dumps({'cells': [{'id': 'c1', 'cell_type': 'code', 'source': ['x = 1\n']}],
                                        'metadata': {'kernelspec': {'language': 'python'}}}), encoding='utf-8')
        self.assertEqual(guard({'tool_name': 'NotebookEdit', 'cwd': str(self.repo.path), 'tool_input': {
            'notebook_path': str(notebook), 'cell_id': 'c1', 'new_source': 'x = 1  # why'}})[0], 'deny')
        self.assertEqual(Path(self.file).read_text(encoding='utf-8'), 'def add(a, b):\n    # adds two numbers\n    return a + b\n')

    def test_code_strings_urls_and_kept_comments_pass(self):
        self.assertEqual(self.edit('    return a + b', '    return f"{a}#{b}" + "http://example.test"'), (None, ''))
        self.assertEqual(self.edit('    # adds two numbers\n', '    # adds two numbers\n    a = int(a)\n'), (None, ''))
        decision, reason = guard({'tool_name': 'Write', 'cwd': str(self.repo.path),
                                  'tool_input': {'file_path': str(self.repo.path / 'run.lua'), 'content': 'a = 1 -- x\n'}})
        self.assertEqual(decision, 'warn')
        self.assertIn('not checked', reason)

    def test_a_commit_is_checked_on_what_it_commits_only(self):
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b  # staged\n')
        self.repo.git('add', 'app.py')
        decision, reason = guard({'tool_name': 'Bash', 'cwd': str(self.repo.path), 'tool_input': {'command': 'git commit -m x'}})
        self.assertEqual(decision, 'deny')
        self.assertIn('# staged', reason)
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b\n')
        self.repo.git('add', 'app.py')
        self.repo.write('other.py', 'X = 1\n')
        self.repo.git('add', 'other.py')
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b  # theirs\n')
        command = {'tool_name': 'Bash', 'cwd': str(self.repo.path)}
        self.assertEqual(guard({**command, 'tool_input': {'command': 'git commit -m x'}}), (None, ''))
        self.assertEqual(guard({**command, 'tool_input': {'command': 'git commit -am x'}})[0], 'deny')
        self.assertEqual(guard({**command, 'tool_input': {'command': 'git commit -m x app.py'}})[0], 'deny')

    def test_what_a_commit_takes_from_the_working_tree_is_checked_wherever_it_runs(self):
        self.repo.write('src/m.py', 'X = 1\n')
        self.repo.commit('module')
        self.repo.write('src/m.py', 'X = 1  # unstaged\n')
        self.repo.write('new.py', 'Y = 1  # untracked\n')
        bash = {'tool_name': 'Bash', 'cwd': str(self.repo.path)}
        everything = 'every changed file counts'
        for command, found in (('git add -A && git commit -m x', everything), ('git add src/m.py; git commit -m x', everything),
                               ('cd src && git add . && git commit -m x', everything), ('git add "(grp)/n.py" && git commit -m x', everything),
                               ('git add ~/repo/new.py && git commit -m x', everything), ('git add src\ngit commit -m x src/m.py', everything),
                               ('git add new.py && git add src && git -C . commit -m x', everything),
                               ("git add new.py && sh -c 'git commit -m x'", 'as its own command'),
                               ('sh -c "git add -A && git commit -m x"', 'as its own command'),
                               ('git --work-tree build add -A && git commit -m x', 'as its own command'),
                               ('GIT_WORK_TREE=build git add -A && git commit -m x', 'as its own command'),
                               ('git -c core.excludesFile= add new.py && git commit -m x', 'as its own command'),
                               ('git add -A && git --work-tree=build commit -m x', 'as its own command'),
                               ('while git add . && git commit -m x; do cp a b; done', 'as its own command'),
                               ('git add "-f" new.py && git commit -m x', 'as its own command'),
                               ('git add {new,m}.py && git commit -m x', 'as its own command'),
                               ('F="new.py src/m.py"; git add $F && git commit -m x', 'as its own command'),
                               ('git add "$F" && git commit -m x', 'as its own command'),
                               ('git add -f new.py && git commit -m x', 'as its own command'),
                               ('git add -A && python make.py && git commit -m x', 'as its own command'),
                               ('sh -c "git add -A" && git commit -m x', 'as its own command')):
            with self.subTest(command=command):
                decision, reason = guard({**bash, 'tool_input': {'command': command}})
                self.assertEqual(decision, 'deny')
                self.assertIn(found, reason)
                if found == everything:
                    self.assertIn('# untracked', reason)
                    self.assertIn('# unstaged', reason)
        inside = {'tool_name': 'PowerShell', 'cwd': str(self.repo.path / 'src')}
        for command in ('git add (Get-Content list.txt); git commit -m x', 'cd (Split-Path $PWD); git add .; git commit -m x',
                        'git add .; cd (Join-Path .. other); git commit -am x', "git add new.py,'-f'; git commit -m x", 'git add @o; git commit -m x'):
            with self.subTest(command=command):
                self.assertIn('as its own command', guard({**inside, 'tool_input': {'command': command}})[1])
        self.repo.write('src/m.py', 'X = 1\n')
        (self.repo.path / 'new.py').unlink()
        for command in ('git add -A && git commit -m x', 'cd src && git add .; git commit -m x && echo done'):
            with self.subTest(command=command):
                self.assertEqual(guard({**bash, 'tool_input': {'command': command}}), (None, ''))
        self.assertEqual(guard({**bash, 'tool_input': {'command': 'git add . && git commit -m x; cp a b; git commit -am y'}})[0], 'deny')
        self.repo.write('src/m.py', 'X = 1  # unstaged\n')
        for command in ('git commit -m x .', 'git commit -m x src', 'git commit -m x src/m.py', 'git commit -m x -- "*.py"',
                        'git commit -am x', 'git commit --pathspec-from-file=list.txt -m x', 'git commit -m x :/src/m.py'):
            with self.subTest(command=command):
                self.assertEqual(guard({**bash, 'tool_input': {'command': command}})[0], 'deny')
        self.assertEqual(guard({**bash, 'tool_input': {'command': 'git commit -mfixall'}}), (None, ''))
        outside = {'tool_name': 'Bash', 'cwd': str(self.repo.root)}
        for command in ('git -C work commit -am x', 'cd work && git commit -am x'):
            with self.subTest(command=command):
                self.assertEqual(guard({**outside, 'tool_input': {'command': command}})[0], 'deny')
        decision, reason = guard({**outside, 'tool_input': {'command': 'git commit -m x'}})
        self.assertEqual(decision, 'deny')
        self.assertIn('Cannot tell which repository', reason)

    def test_a_commit_inside_a_nested_shell_and_a_hook_installed_before_comments(self):
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b  # staged\n')
        bash = {'tool_name': 'Bash', 'cwd': str(self.repo.path)}
        self.assertEqual(guard({**bash, 'tool_input': {'command': "git add app.py && sh -c 'git commit -m x'"}})[0], 'deny')
        self.repo.git('add', 'app.py')
        self.assertEqual(guard({**bash, 'tool_input': {'command': "sh -c 'git commit -m x'"}})[0], 'deny')
        self.assertEqual(guard({**bash, 'tool_input': {'command': 'env GIT_EDITOR=true git commit -m x'}})[0], 'deny')
        self.assertEqual(guard({**bash, 'tool_input': {'command': 'git commit -m x'}}, '--ci-base', 'origin/main'), (None, ''))
        self.assertEqual(guard({'tool_name': 'Write', 'cwd': str(self.repo.path), 'tool_input': {
            'file_path': str(self.repo.path / 'n.py'), 'content': 'x = 1  # why\n'}}, '--ci-base', 'origin/main'), (None, ''))

    def test_restoring_a_removed_comment_passes_against_the_base(self):
        self.repo.write('app.py', 'def add(a, b):\n    return a + b\n')
        self.assertEqual(self.edit('def add(a, b):\n', 'def add(a, b):\n    # adds two numbers\n'), (None, ''))
        self.repo.commit('drop the comment')
        restore = {'tool_name': 'Write', 'cwd': str(self.repo.path), 'tool_input': {
            'file_path': self.file, 'content': 'def add(a, b):\n    # adds two numbers\n    return a + b\n'}}
        self.assertEqual(guard(restore)[0], 'deny', 'without --ci-base the base is HEAD')
        self.assertEqual(guard(restore, '--comments', '--ci-base', 'no-such-ref')[0], 'deny', 'an unknown base falls back to HEAD')
        self.assertEqual(guard(restore, '--comments', '--ci-base', 'origin/main'), (None, ''))
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b\n')
        self.repo.git('add', 'app.py')
        commit = {'tool_name': 'Bash', 'cwd': str(self.repo.path), 'tool_input': {'command': 'git commit -m x'}}
        self.assertEqual(guard(commit)[0], 'deny')
        self.assertEqual(guard(commit, '--comments', '--ci-base', 'origin/main'), (None, ''))
        self.assertEqual(guard({**commit, 'tool_input': {'command': 'pwsh -Command "git commit -m x"'}},
                               '--comments', '--ci-base', 'origin/main'), (None, ''))
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b  # new\n')
        self.repo.git('add', 'app.py')
        self.assertEqual(guard(commit, '--comments', '--ci-base', 'origin/main')[0], 'deny')

    def test_a_comment_restored_while_its_moved_copy_stays_is_left_to_the_later_checks(self):
        self.repo.write('app.py', 'def add(a, b):\n    return a + b\n')
        self.repo.write('calc.py', 'def add(a, b):\n    # adds two numbers\n    return a + b\n')
        self.repo.commit('move the function')
        restore = {'tool_name': 'Write', 'cwd': str(self.repo.path), 'tool_input': {
            'file_path': self.file, 'content': 'def add(a, b):\n    # adds two numbers\n    return a + b\n'}}
        decision, reason = guard(restore, '--comments', '--ci-base', 'origin/main')
        self.assertEqual(decision, 'warn')
        self.assertIn('may move only with their code', reason)

    def test_a_base_version_that_is_not_text_leaves_the_step_result(self):
        target = self.repo.path / 'legacy.py'
        target.write_bytes('NAME = "caf\xe9"\n'.encode('latin-1'))
        self.repo.commit('legacy file')
        self.repo.git('push', '-q', 'origin', 'feature:main')
        self.repo.git('fetch', '-q', 'origin')
        target.write_bytes('NAME = "cafe"\n'.encode('utf-8'))
        self.repo.commit('as UTF-8')
        edit = {'tool_name': 'Edit', 'cwd': str(self.repo.path), 'tool_input': {'file_path': str(target)}}
        self.assertEqual(guard({**edit, 'tool_input': {**edit['tool_input'], 'old_string': '"cafe"', 'new_string': '"cafes"'}},
                               '--comments', '--ci-base', 'origin/main'), (None, ''))
        decision, reason = guard({**edit, 'tool_input': {**edit['tool_input'], 'old_string': '"cafe"', 'new_string': '"cafe"  # new'}},
                                 '--comments', '--ci-base', 'origin/main')
        self.assertEqual(decision, 'deny')
        self.assertIn('legacy.py:1: no_new_comments: # new', reason)
        self.assertEqual(self.repo.violations('worktree'), [])
        target.write_bytes('NAME = "cafe"  # new\n'.encode('utf-8'))
        self.assertEqual(self.repo.violations('worktree'), [('worktree', 'legacy.py', 1, '# new')])

    def test_running_the_installer_again_updates_an_earlier_guard_entry(self):
        sys.path.insert(0, str(ROOT / 'scripts'))
        self.addCleanup(sys.path.remove, str(ROOT / 'scripts'))
        import install_agent_hooks
        settings = self.repo.path / '.claude' / 'settings.local.json'
        settings.parent.mkdir()
        earlier = install_agent_hooks.commands(self.repo.path, 'origin/main')[0].replace(' --comments', '')
        settings.write_text(json.dumps({'hooks': {'PreToolUse': [{'matcher': 'Bash', 'hooks': [
            {'type': 'command', 'command': earlier, 'timeout': 200}]}]}}), encoding='utf-8')
        install_agent_hooks.install(self.repo.path, prompts=False, readiness=False, second_look=False)
        capture = install_agent_hooks.commands(self.repo.path)[1]
        data = json.loads(settings.read_text(encoding='utf-8'))
        data['hooks']['UserPromptSubmit'] = [{'matcher': '', 'hooks': [{'type': 'command', 'command': capture}]}]
        settings.write_text(json.dumps(data), encoding='utf-8')
        install_agent_hooks.install(self.repo.path, readiness=False, second_look=False)
        self.assertEqual(len(json.loads(settings.read_text(encoding='utf-8'))['hooks']['UserPromptSubmit']), 1)
        entries = json.loads(settings.read_text(encoding='utf-8'))['hooks']['PreToolUse']
        self.assertEqual([entry['matcher'] for entry in entries], ['Bash|PowerShell', 'Write|Edit|MultiEdit|NotebookEdit'])
        self.assertTrue(all('--comments' in entry['hooks'][0]['command'] for entry in entries))
        self.assertIn('--ci-base "origin/main"', entries[0]['hooks'][0]['command'])

    def test_the_first_commit_of_a_repository_is_checked_like_any_other(self):
        fresh = self.repo.root / 'fresh'
        self.repo.git('init', '-q', '-b', 'work', str(fresh), cwd=self.repo.root)
        (fresh / 'app.py').write_text("print('hello')\n", encoding='utf-8')
        self.repo.git('add', 'app.py', cwd=fresh)
        commit = {'tool_name': 'Bash', 'cwd': str(fresh), 'tool_input': {'command': 'git commit -m First'}}
        for flags in (('--comments',), ('--comments', '--ci-base', 'origin/main')):
            with self.subTest(flags=flags):
                self.assertEqual(guard(commit, *flags), (None, ''))
        (fresh / 'app.py').write_text("print('hello')  # greets\n", encoding='utf-8')
        self.assertEqual(guard({**commit, 'tool_input': {'command': 'git commit -am First'}})[0], 'deny')
        self.repo.git('add', 'app.py', cwd=fresh)
        decision, reason = guard(commit)
        self.assertEqual(decision, 'deny')
        self.assertIn('app.py:1: no_new_comments: # greets', reason)

    def test_completing_a_merge_keeps_the_comments_of_the_merged_branch(self):
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return b + a\n')
        self.repo.commit('feature side')
        self.repo.git('checkout', '-q', 'main')
        self.repo.write('rates.py', 'RATE = 2\n# agreed with the finance team\n')
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return sum((a, b))\n')
        self.repo.commit('main side')
        self.repo.git('push', '-q', 'origin', 'main')
        self.repo.git('checkout', '-q', 'feature')
        with self.assertRaises(AssertionError):
            self.repo.git('merge', 'origin/main')
        commit = {'tool_name': 'Bash', 'cwd': str(self.repo.path), 'tool_input': {'command': 'git commit --no-edit'}}
        for text, expected in (('    return sum((b, a))\n', None), ('    return sum((b, a))  # both\n', 'deny')):
            self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n' + text)
            self.repo.git('add', 'app.py')
            for flags in (('--comments',), ('--comments', '--ci-base', 'origin/main')):
                with self.subTest(expected=expected, flags=flags):
                    decision, reason = guard(commit, *flags)
                    self.assertEqual(decision, expected, reason)
                    self.assertNotIn('finance', reason)

    @unittest.skipUnless(os.name == 'nt', 'Git Bash paths exist on Windows')
    def test_a_commit_in_a_git_bash_folder_is_checked(self):
        drive, rest = self.repo.path.resolve().as_posix().split(':', 1)
        folder = f'/{drive.lower()}{rest}'
        outside = {'tool_name': 'Bash', 'cwd': str(self.repo.root)}
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return b + a\n')
        for text, expected in (('', None), ('ZERO = 0  # nothing\n', 'deny')):
            self.repo.write('zero.py', text)
            self.repo.git('add', '-A')
            for command in (f'cd "{folder}" && git commit -m x', f'git -C "{folder}" commit -m x'):
                with self.subTest(command=command, expected=expected):
                    self.assertEqual(guard({**outside, 'tool_input': {'command': command}})[0], expected)
        decision, reason = guard({**outside, 'tool_input': {'command': 'cd /gone/shop && git commit -m x'}})
        self.assertEqual(decision, 'deny')
        self.assertIn('/gone/shop', reason)
        self.assertIn('C:/...', reason)

    def test_the_push_check_does_not_import_the_modules_of_the_project(self):
        self.repo.write('email/__init__.py', 'X = 1\n')
        self.repo.write('tests/test_app.py', 'def test_add():\n    assert 1 + 1 == 2\n')
        self.repo.commit('own package')
        push = {'tool_name': 'Bash', 'cwd': str(self.repo.path), 'tool_input': {'command': 'git push origin feature'}}
        self.assertEqual(guard(push, '--ci-base', 'origin/main'), (None, ''))

    def test_a_commit_in_a_nested_shell_after_cd_is_checked_where_it_runs(self):
        other = self.repo.root / 'other'
        other.mkdir()
        for args in (('init', '-q'), ('config', 'user.email', 'dev@example.invalid'), ('config', 'user.name', 'dev'),
                     ('commit', '-q', '--allow-empty', '-m', 'start')):
            self.repo.git(*args, cwd=other)
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b  # staged\n')
        self.repo.git('add', 'app.py')
        bash = {'tool_name': 'Bash', 'cwd': str(other)}
        for command in ("cd ../work && sh -c 'git commit -m x'", 'cd ../work && pwsh -Command "git commit -m x"'):
            with self.subTest(command=command):
                self.assertEqual(guard({**bash, 'tool_input': {'command': command}})[0], 'deny')

    def test_a_warning_does_not_hide_a_later_denial(self):
        self.repo.write('run.lua', 'a = 1\n')
        self.repo.git('add', 'run.lua')
        command = {'tool_name': 'Bash', 'cwd': str(self.repo.path)}
        self.assertEqual(guard({**command, 'tool_input': {'command': 'git commit -m x'}})[0], 'warn')
        decision, reason = guard({**command, 'tool_input': {'command': 'git commit -m x && git push origin main'}})
        self.assertEqual(decision, 'deny')
        self.assertIn('default branch', reason)

    def test_a_write_is_checked_in_a_project_folder_without_git_and_where_git_cannot_be_started(self):
        folder = self.repo.root / 'coordinator'
        folder.mkdir()
        (folder / 'old.py').write_text('a = 1  # kept\n', encoding='utf-8')
        (folder / 'old.js').write_text('/**\n * Adds two numbers.\n */\n', encoding='utf-8')
        write = {'tool_name': 'Write', 'cwd': str(folder)}
        cases = (('new.py', 'a = 1  # why\n', 'deny'), ('new.py', 'a = 1\n', None), ('old.py', 'a = 2  # kept\n', None),
                 ('notes.md', '# Title\n', None), ('../scratch.py', 'a = 1  # why\n', None), ('moved.py', 'b = 1  # kept\n', 'warn'),
                 ('new.py', 'b = 1  # kep\n', 'deny'), ('new.js', '/**\n * Loads the rows.\n */\n', 'deny'),
                 ('new.js', '/**\n * Adds two numbers.\n */\n', 'warn'), ('new.py', 'a = (1,\n', 'warn'),
                 ('old.py', 'a = 1  # kept\nb = 1  # kept\n', 'deny'), ('.git/hooks/check.py', 'a = 1  # why\n', None))
        broken = self.repo.root / 'broken'
        broken.mkdir()
        (broken / 'git.exe').write_bytes(b'not a program')
        (broken / 'git').write_bytes(b'not a program')
        for hidden in ({}, {'PATH': os.path.dirname(sys.executable)}, {'PATH': str(broken)}):
            for name, content, expected in cases:
                with self.subTest(name=name, content=content, hidden=hidden.get('PATH')), patch.dict(os.environ, hidden):
                    os.environ.pop('CLAUDE_PROJECT_DIR', None)
                    self.assertEqual(guard({**write, 'tool_input': {'file_path': str(folder / name), 'content': content}})[0], expected)
        with patch.dict(os.environ, {'PATH': os.path.dirname(sys.executable)}):
            push = {'tool_name': 'Bash', 'cwd': str(folder)}
            self.assertEqual(guard({**push, 'tool_input': {'command': 'ls'}})[0], None)
            self.assertEqual(guard({**push, 'tool_input': {'command': 'git push'}})[0], 'deny')

    def test_files_the_rule_does_not_cover_are_left_alone_and_a_move_is_left_to_the_gate(self):
        write = {'tool_name': 'Write', 'cwd': str(self.repo.path)}
        outside = self.repo.root / 'scratch.py'
        self.assertEqual(guard({**write, 'tool_input': {'file_path': str(outside), 'content': 'x = 1  # scratch\n'}}), (None, ''))
        (self.repo.path / 'data.csv').write_bytes('caf\xe9;1\n'.encode('latin-1'))
        self.assertEqual(guard({**write, 'tool_input': {'file_path': str(self.repo.path / 'data.csv'), 'content': 'a;1\n'}}),
                         (None, ''))
        wide = self.repo.path / 'Wide.cs'
        wide.write_bytes('int a;\n'.encode('utf-16'))
        decision, reason = guard({'tool_name': 'Edit', 'cwd': str(self.repo.path), 'tool_input': {
            'file_path': str(wide), 'old_string': 'int a;', 'new_string': 'int a; // x'}})
        self.assertEqual(decision, 'warn')
        self.assertIn('not UTF-8', reason)
        decision, reason = guard({**write, 'tool_input': {'file_path': str(self.repo.path / 'calc.py'),
                                                          'content': 'def add(a, b):\n    # adds two numbers\n    return a + b\n'}})
        self.assertEqual(decision, 'warn')
        self.assertIn('may move only with their code', reason)
        self.repo.write('lib.ts', '/**\n * Formats a date.\n */\nexport const f = 1;\n')
        self.repo.write('README.md', 'Notes\n# retries\n')
        self.repo.commit('docs and helpers')
        for name, content in (('web/new.ts', '/**\n * Computes the order total.\n */\nexport const t = 1;\n'),
                              ('src/r.py', 'x = 1  # retries\n')):
            with self.subTest(name=name):
                self.assertEqual(guard({**write, 'tool_input': {'file_path': str(self.repo.path / name),
                                                                'content': content}})[0], 'deny')

    def test_a_crlf_file_is_edited_by_its_text_and_a_broken_setup_denies(self):
        target = self.repo.path / 'crlf.py'
        target.write_bytes(b'def a():\r\n    return 1\r\n')
        decision, _ = guard({'tool_name': 'Edit', 'cwd': str(self.repo.path), 'tool_input': {
            'file_path': str(target), 'old_string': 'def a():\n    return 1', 'new_string': 'def a():\n    return 1  # one'}})
        self.assertEqual(decision, 'deny')
        for path, reason in (('', 'No module named'), (str(ROOT), 'but was found in')):
            done = subprocess.run([sys.executable, str(GUARD), '--framework', str(self.repo.root / 'missing'), '--comments'],
                                  input=json.dumps({'tool_name': 'Write', 'cwd': str(self.repo.path), 'tool_input': {
                                      'file_path': self.file, 'content': 'x = 1\n'}}).encode('utf-8'), capture_output=True,
                                  timeout=120, env={**os.environ, 'PYTHONPATH': path})
            with self.subTest(path=path):
                self.assertEqual((done.returncode, done.stderr), (0, b''))
                value = json.loads(done.stdout.decode('utf-8'))['hookSpecificOutput']
                self.assertEqual(value['permissionDecision'], 'deny')
                self.assertIn('could not run', value['permissionDecisionReason'])
                self.assertIn(reason, value['permissionDecisionReason'])

    def test_a_shell_write_is_not_seen_before_it_happens_but_after_it(self):
        command = "printf 'X = 1  # shell\\n' > shell.py"
        self.assertEqual(guard({'tool_name': 'Bash', 'cwd': str(self.repo.path), 'tool_input': {'command': command}}),
                         (None, ''))
        self.repo.write('shell.py', 'X = 1  # shell\n')
        self.assertEqual(self.repo.violations('untracked'), [('untracked', 'shell.py', 1, '# shell')])


@unittest.skipUnless(shutil.which('git'), 'git required')
class FinishTests(unittest.TestCase):
    def setUp(self):
        self.repo = Repository(self)
        self.store = type('Store', (), {})()
        self.store.repo = self.repo.path
        self.store.project_id = 'p'
        self.store.task = lambda task_id: {'contract': {}}
        self.store.db = sqlite3.connect(':memory:')
        self.store.db.execute('CREATE TABLE runtime_records(kind TEXT, key TEXT, revision INT, payload TEXT, updated TEXT, '
                              'PRIMARY KEY(kind, key))')
        task = {'task_id': 't', 'contract': {'id': 't', 'request': 'Change add'}, 'proposal': {'summary': 'Swap'},
                'contract_hash': 'c', 'proposal_hash': 'p'}
        snapshot = patch('ase.tasks.TaskService.snapshot', side_effect=lambda task_id: task)
        snapshot.start()
        self.addCleanup(snapshot.stop)

    def finish(self, **overrides):
        with patch('ase.finish.GateService.gate', return_value={'status': 'APPROVED', 'reasons': []}):
            return finish(self.store, 't', 'origin/main', **overrides)

    def test_finish_names_each_violation_with_its_stage(self):
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b  # committed\n')
        self.repo.write('tests/test_app.py', 'def test_add():\n    assert 1 + 1 == 2\n')
        self.repo.commit('comment')
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b  # committed\n# staged\n')
        self.repo.git('add', 'app.py')
        self.repo.write('new.ts', '/** new */\nexport {};\n')
        result = self.finish()
        self.assertEqual(result['status'], 'NOT_READY')
        named = [reason for reason in result['reasons'] if reason.startswith(comments.PREFIX)]
        self.assertEqual(len(named), 3, result['reasons'])
        self.assertIn('app.py:3: no_new_comments: # committed', named[0])
        self.assertTrue(named[0].endswith('[commit]'))
        self.assertIn('app.py:4: no_new_comments: # staged', named[1])
        self.assertIn('[index, not committed]', named[1])
        self.assertIn('new.ts:1: no_new_comments: /** new */', named[2])

    def test_restoring_a_comment_the_branch_removed_is_ready(self):
        self.repo.write('app.py', 'def add(a, b):\n    return a + b\n')
        self.repo.write('tests/test_app.py', 'def test_add():\n    assert 1 + 1 == 2\n')
        self.repo.commit('drop the comment')
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b\n')
        result = self.finish()
        self.assertFalse([reason for reason in result['reasons'] if reason.startswith(comments.PREFIX)], result['reasons'])

    def test_an_override_for_another_check_leaves_the_rule_in_force(self):
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b  # sum\n')
        self.repo.write('tests/test_app.py', 'def test_add():\n    assert 1 + 1 == 2\n')
        self.repo.commit('comment')
        result = self.finish(allow_large=True, allow_test_removal=True, override_ref='chat:owner',
                             override_quote='The large diff is fine.')
        self.assertEqual(result['status'], 'NOT_READY')
        self.assertTrue(any('app.py:3: no_new_comments: # sum' in reason for reason in result['reasons']))

    def test_a_clean_change_is_ready_and_unchecked_files_are_listed(self):
        self.repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return b + a\n')
        self.repo.write('run.lua', 'a = 1 -- note\n')
        self.repo.write('tests/test_app.py', 'def test_add():\n    assert 1 + 1 == 2\n')
        self.repo.commit('clean')
        result = self.finish()
        self.assertEqual(result['status'], 'READY', result['reasons'])
        self.assertTrue(any('run.lua' in row and 'not checked' in row for row in result['not_verified']), result['not_verified'])


@unittest.skipUnless(shutil.which('git'), 'git required')
class GateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ase-comment-gate-')
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.repo, self.home = root / 'work', root / 'state'
        (self.repo / 'src').mkdir(parents=True)
        (self.repo / 'src' / 'orders.py').write_text('def total(orders):\n    return sum(orders)\n', encoding='utf-8')
        for args in (('init', '-b', 'feature/x'), ('config', 'user.email', 'dev@example.invalid'),
                     ('config', 'user.name', 'dev'), ('add', '.'), ('commit', '-m', 'baseline')):
            subprocess.run(['git', '-C', str(self.repo), *args], check=True, capture_output=True)
        self.open()
        value = {'id': 'g', 'schema_version': 2, 'profile': 'software', 'risk': 'LOW', 'request': 'Count only open orders.',
                 'scope': {'resources': ['src'], 'effects': ['file_write']},
                 'acceptance': [{'id': 'AC1', 'expected': 'Open orders only.', 'mandatory': True, 'evidence_ids': ['t']}],
                 'evidence': [{'id': 't', 'kind': 'command', 'argv': [sys.executable, '-c', 'print(1)']}],
                 'stages': [{'id': 'change', 'scope': {'resources': ['src'], 'effects': ['file_write']},
                             'acceptance_ids': ['AC1'], 'depends_on': []}], 'unknowns': []}
        TaskService(self.store).create(value)
        task = TaskService(self.store).snapshot('g')
        WorkflowController(self.store, runner=None)._save('baseline', 'g', source_snapshot(self.store, task['contract'], task_id='g'))

    def open(self):
        self.store = Store(self.repo, self.home)
        self.addCleanup(self.store.close)

    def reasons(self):
        return [reason for reason in GateService(self.store).gate('g')['reasons'] if reason.startswith(comments.PREFIX)]

    def test_the_gate_names_the_comment_in_a_restored_session_and_drops_it_once_removed(self):
        target = self.repo / 'src' / 'orders.py'
        target.write_text('def total(orders):\n    return sum(o for o in orders if o.open)  # open only\n', encoding='utf-8')
        self.assertEqual(len(self.reasons()), 1)
        self.assertIn('src/orders.py:2: no_new_comments: # open only', self.reasons()[0])
        self.store.close()
        self.open()
        self.assertEqual(len(self.reasons()), 1, 'a new session or process gets the same verdict')
        target.write_text('def total(orders):\n    return sum(o for o in orders if o.open)\n', encoding='utf-8')
        self.assertEqual(self.reasons(), [])

    def test_before_the_first_run_the_baseline_taken_at_approval_is_used(self):
        from ase.state import read_record, transaction, write_record
        from ase.tasks import record_baseline
        task = TaskService(self.store).snapshot('g')
        record_baseline(self.store, 'g', task['contract'], kind='approval_baseline')
        with transaction(self.store.db) as db:
            old = read_record(db, 'baseline', 'g')
            write_record(db, 'baseline', 'g', None, expected_revision=old['revision'])
        (self.repo / 'src' / 'orders.py').write_text('def total(orders):\n    return 0  # zero\n', encoding='utf-8')
        self.assertIn('src/orders.py:2: no_new_comments: # zero', ' '.join(self.reasons()))

    def test_unreadable_project_rules_do_not_switch_the_check_off(self):
        (self.repo / 'src' / 'orders.py').write_text('def total(orders):\n    """Open orders."""\n    return 0\n', encoding='utf-8')
        with patch('ase.review.hunks.load_patterns', side_effect=ValueError('change_justification.similar_line_ratio')):
            found = self.reasons()
        self.assertTrue(found[0].startswith(comments.PREFIX + 'checked with the default rules'), found)
        self.assertIn('src/orders.py:2: no_new_comments: """Open orders."""', found[1])


@unittest.skipUnless(shutil.which('git'), 'git required')
class RuntimeCandidateTests(unittest.TestCase):
    def test_a_candidate_adding_a_comment_is_held_before_the_write(self):
        import hashlib
        from ase.adapters import get_adapter
        from ase.discovery import discover_capabilities, record_discovery
        from ase.local_edit_intent import prepare_local_edits
        from ase.runner import Runner
        from ase.state import read_record
        from ase.workflow import EDIT_SCHEMA, _target
        from test_runner import FIXTURE, UNHURRIED_SECONDS
        temporary = tempfile.TemporaryDirectory(prefix='ase-comment-candidate-')
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        repo = base / 'work'
        repo.mkdir()
        (repo / 'a.py').write_bytes(b'X = 1\n')
        store = Store(repo, base / 'state')
        self.addCleanup(store.close)
        tasks = TaskService(store)
        task = tasks.create({'id': 'c', 'schema_version': 2, 'profile': 'document', 'request': 'Set X to two.',
                             'scope': {'resources': ['a.py'], 'effects': ['file_write']},
                             'acceptance': [{'id': 'A', 'expected': 'X is two.', 'evidence_ids': ['a']}],
                             'evidence': [{'id': 'a', 'kind': 'artifact', 'path': 'a.py'}],
                             'stages': [{'id': 'draft', 'acceptance_ids': ['A']}], 'unknowns': [],
                             'execution_policy': {'recovery_mode': 'progress', 'max_stage_cycles': 1, 'max_task_cycles': 1,
                                                  'active_time_budget_seconds': 60}})
        task = tasks.propose('c', {'summary': 'Set X', 'stage_ids': ['draft']}, expected_revision=task['revision'])
        task = tasks.approve('c', proposal_hash=task['proposal_hash'], user_message_ref='test:owner', approved_stage_ids=['draft'])
        stage = task['contract']['stages'][0]
        record_discovery(store, 'c', discover_capabilities(store.project, scope={'resources': ['a.py']}, backend_config={}),
                         expected_revision=0)
        edits = [{'path': 'a.py', 'operation': 'write', 'before_sha256': hashlib.sha256(b'X = 1\n').hexdigest(),
                  'content': 'X = 2  # two now\n'}]
        provider = base / 'provider.py'
        provider.write_text(FIXTURE.replace("payload = {'verdict':'PASS'}", 'payload = ' + repr(
            {'edits': edits, 'summary': 'Protocol fixture proposes one edit'})), encoding='utf-8')
        trusted = base / 'trusted'
        trusted.mkdir()
        runner = Runner({'executable': sys.executable, 'executable_args': [str(provider), 'success', 'codex'],
                         'trusted_cwd': str(trusted), 'protocol_only': True}, store.root / 'tasks/c/sessions')
        controller = WorkflowController(store, runner=runner)
        controller.reserve_cycle('c', 'draft')
        progress = read_record(store.db, 'cycle', 'c:draft')['payload']
        authority = controller._stage_authority(task, stage)
        progress['candidate_authority'] = authority
        controller._save('cycle', 'c:draft', progress)
        request = controller._request('c', 'implementation', EDIT_SCHEMA, {'stage': stage, 'candidate_id': progress['candidate_id']})
        receipt = runner.run(get_adapter('codex'), request, timeout=UNHURRIED_SECONDS)['receipt']
        controller._save('implementation', 'c', receipt)
        controller._save('stage_implementation', 'c:draft', receipt)
        progress = prepare_local_edits(controller, task, stage, progress, receipt, authority, None, _target, EDIT_SCHEMA)
        self.assertEqual(progress['phase'], 'CANDIDATE_BLOCKED')
        self.assertIn('a.py:1: no_new_comments: # two now', ' '.join(progress['candidate_blocker']['blocked_reasons']))
        self.assertEqual((repo / 'a.py').read_bytes(), b'X = 1\n')


@unittest.skipUnless(shutil.which('git'), 'git required')
class RuntimeRestoreTests(unittest.TestCase):
    def test_a_candidate_restoring_a_comment_head_has_is_not_held(self):
        import hashlib
        repo = Repository(self)
        repo.write('app.py', 'def add(a, b):\n    return a + b\n')
        plan = {'edits': [{'path': 'app.py', 'operation': 'write',
                           'before_sha256': hashlib.sha256(b'def add(a, b):\n    return a + b\n').hexdigest()}]}
        restored = 'def add(a, b):\n    # adds two numbers\n    return a + b\n'
        self.assertEqual(comments.edit_blockers(repo.path, plan, [{'content': restored}]), [])
        held = comments.edit_blockers(repo.path, plan, [{'content': restored.replace('a + b', 'a + b  # new')}])
        self.assertEqual(len(held), 1)
        self.assertIn('app.py:3: no_new_comments: # new', held[0])
        repo.write('app.py', 'def add(a, b):\n    # adds two numbers\n    return a + b\n')
        plan['edits'][0]['before_sha256'] = 'x'
        twice = 'def add(a, b):\n    # adds two numbers\n    # adds two numbers\n    return a + b\n'
        self.assertEqual(len(comments.edit_blockers(repo.path, plan, [{'content': twice}])), 1)


if __name__ == '__main__':
    unittest.main()
