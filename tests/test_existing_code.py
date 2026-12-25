from itertools import zip_longest
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ase import ci_check
from ase.protocol import validate_payload
from ase.evidence.representation import part_key
from ase.review import blind, existing_code as search, justification_sessions as sessions, service
from ase.review.complexity import count
from ase.review.existing_code import IDIOM_PLACES, existing_code
from ase.review.hunks import diff_hunks, patterns_from
from ase.runner import verify_receipt
from ase.state import read_record
from test_change_justification import PROVIDER, GateFixture
import test_review_packet
from test_review_packet import PacketFixture
from test_runner import patched_verify_receipt

PATTERNS = patterns_from('')
WORKING_DAYS = '''def working_days(start, end, holidays):
    days = [start + timedelta(offset) for offset in range((end - start).days)]
    if not holidays:
        return len([day for day in days if day.weekday() < SATURDAY])
    return len([day for day in days if day.weekday() < SATURDAY and day not in holidays])
'''
COPIED = WORKING_DAYS.replace('working_days', 'delivery_time')
RENAMED = '''def delivery_time(ordered, due, closed):
    dates = [ordered + timedelta(step) for step in range((due - ordered).days)]
    if not closed:
        return len([date for date in dates if date.weekday() < SATURDAY])
    return len([date for date in dates if date.weekday() < SATURDAY and date not in closed])
'''
SHARED = 'src/shared/dates.py'
ORDERS = 'src/orders/export.py'
ANSWERING_PROVIDER = PROVIDER + (
    " if purpose == 'complexity_review':\n"
    "  payload['hit_answers'] = [{'item': n + 1, 'at': hit['at'], 'fits': pathlib.Path('fits').exists(),\n"
    "   'why': 'Scripted answer.'} for n, thing in enumerate(request['handoff']['new_things']) for hit in thing.get('hits', [])]\n")


def searched(before, after):
    files = [(path, before.get(path), after.get(path)) for path in sorted({*before, *after})
             if before.get(path) != after.get(path)]
    hunks = diff_hunks(files, PATTERNS)
    return existing_code(count(hunks, PATTERNS)[0], hunks, after, PATTERNS)


def hits(before, after, kind='functions'):
    return [hit for thing in searched(before, after) if thing['kind'] == kind for hit in thing.get('hits', [])]


class SearchTests(unittest.TestCase):
    before = {SHARED: 'SATURDAY = 5\n\n\n' + WORKING_DAYS, ORDERS: 'ROWS = []\n'}

    def added(self, code, path=ORDERS, before=None):
        before = self.before if before is None else before
        return before, {**before, path: before.get(path, '') + '\n\n' + code}

    def test_a_copied_helper_is_found_anywhere_in_the_repository_also_with_other_variable_names(self):
        for name, code in (('copied', COPIED), ('renamed', RENAMED)):
            with self.subTest(name):
                found, = hits(*self.added(code))
                self.assertEqual(found['at'], SHARED + ':4')
                self.assertEqual(found['excerpt'][0], '4: def working_days(start, end, holidays):')
                self.assertIn('8: return len([day for day in days if day.weekday() < SATURDAY and day not in holidays])',
                              found['excerpt'])

    def test_the_lines_of_a_repeated_function_are_reported_once(self):
        found = searched(*self.added(COPIED))
        self.assertEqual({thing['kind'] for thing in found}, {'functions', 'conditions'})
        self.assertEqual([thing['kind'] for thing in found if 'hits' in thing], ['functions'])

    def test_two_new_copies_name_each_other_once(self):
        before = {ORDERS: 'ROWS = []\n'}
        after = {ORDERS: 'ROWS = []\n\n\n' + COPIED, SHARED: WORKING_DAYS}
        self.assertEqual([hit['at'] for hit in hits(before, after)], [SHARED + ':1'])

    def test_a_hit_names_the_function_around_it_also_after_a_nested_one_and_a_wrapped_heading(self):
        nested = '    def shifted(day):\n        return day + timedelta(1)\n'
        heading, body = WORKING_DAYS.split('\n', 1)
        for name, code in (('nested', heading + '\n' + nested + body),
                           ('wrapped', 'def working_days(\n    start, end, holidays\n):\n' + body)):
            with self.subTest(name):
                before = {SHARED: 'SATURDAY = 5\n\n\n' + code, ORDERS: 'ROWS = []\n'}
                self.assertEqual([hit['at'] for hit in hits(*self.added(COPIED, before=before))], [SHARED + ':4'])

    def test_a_long_unbroken_word_in_the_repository_does_not_stall_the_search(self):
        before, after = self.added(COPIED)
        blob = {'src/shared/blob.py': 'A' * 200000 + '\n'}
        started = time.monotonic()
        self.assertEqual(len(hits({**before, **blob}, {**after, **blob})), 1)
        self.assertLess(time.monotonic() - started, 30)

    def test_a_new_flat_file_of_thousands_of_lines_does_not_stall_the_search(self):
        for path, head, row, end in (
                ('db/seed.sql', '', "INSERT INTO Cities (Id, Name) VALUES (%d, N'City number %d');\n", ''),
                ('web/orders.ts', 'export const texts = {\n', "  'orders.row%d.title': 'Order row %d is open',\n", '};\n'),
                ('src/Seed.cs', 'public class Seed\n{\n    public static void Fill(Shop shop)\n    {\n',
                 '        shop.Cities.Add(new City(%d, "City number %d"));\n', '    }\n}\n')):
            with self.subTest(path):
                rows = head + ''.join(row % (index, index) for index in range(3000)) + end
                before = {'other/' + path: rows.replace('number', 'no.').replace('is open', 'is closed')}
                started = time.monotonic()
                searched(before, {**before, path: rows})
                self.assertLess(time.monotonic() - started, 5)

    def test_shared_literals_and_calls_are_found_when_no_line_is_repeated(self):
        before = {'src/shared/codes.py': "def clean(value):\n    text = normalize('NFKC', value)\n"
                                         "    return text.translate(INVISIBLE)\n", ORDERS: 'ROWS = []\n'}
        code = "def order_code(row):\n    return normalize('NFKC', row.code).translate(HIDDEN_MARKS).upper()\n"
        self.assertEqual([hit['at'] for hit in hits(*self.added(code, before=before))], ['src/shared/codes.py:1'])

    def test_copied_lines_that_belong_to_no_new_thing_are_found_in_any_language(self):
        request = ('        using var request = new HttpRequestMessage(HttpMethod.Post, _options.Url);\n'
                   '        request.Headers.Add("X-Api-Key", _options.ApiKey);\n'
                   '        request.Content = JsonContent.Create(invoice);\n'
                   '        using var response = await _client.SendAsync(request, token);\n'
                   '        response.EnsureSuccessStatusCode();\n')
        method = 'public class %s\n{\n    public async Task SaveAsync(Invoice invoice)\n    {\n        _log.Saved(invoice.Id);\n%s    }\n}\n'
        query = ('CREATE PROCEDURE dbo.%s @From date AS\nSELECT o.Id, o.Total, c.Name\nFROM Orders o\n'
                 'JOIN Customers c ON c.Id = o.CustomerId\nWHERE o.Total > 0 AND o.Created >= @From\nORDER BY o.Created;\n')
        table = ('  <table>\n    <tr>\n      <th>Order number</th>\n      <th>Customer name</th>\n      <th>Total amount</th>\n'
                 '    </tr>\n  </table>\n')
        sale = 'contract %s {\n    function pay(address account, uint256 amount) external {\n        paid[account] += amount;\n%s    }\n}\n'
        guards = ('        require(msg.sender == owner, "Only the owner may pay out");\n'
                  '        require(block.timestamp > closingTime, "The sale is still open");\n'
                  '        require(balances[account] >= amount, "The balance is too small");\n')
        for path, before, after, place, line in (
                ('src/Mail.cs', method % ('Mail', ''), method % ('Mail', request), 'src/Bill.cs:3',
                 'using var request = new HttpRequestMessage(HttpMethod.Post, _options.Url);'),
                ('db/report.sql', None, query % 'Report', 'db/open.sql:1', 'SELECT o.Id, o.Total, c.Name'),
                ('web/report.html', '<main>\n</main>\n', '<main>\n' + table + '</main>\n', 'web/open.html:3',
                 '<th>Order number</th>'),
                ('src/Shop.sol', sale % ('Shop', ''), sale % ('Shop', guards), 'src/Sale.sol:2',
                 'require(msg.sender == owner, "Only the owner may pay out");')):
            with self.subTest(path):
                existing = {'src/Bill.cs': method % ('Bill', request), 'db/open.sql': query % 'Open',
                            'web/open.html': '<main>\n' + table + '</main>\n', 'src/Sale.sol': sale % ('Sale', guards)}
                thing, = searched({**existing, path: before} if before else existing, {**existing, path: after})
                self.assertEqual((thing['kind'], thing['line'], [hit['at'] for hit in thing['hits']]), ('lines', line, [place]))

    def test_imports_registrations_and_two_shared_lines_are_no_copied_block(self):
        imports = ("import { HttpClient, HttpParams } from '@angular/common/http';\nimport { Injectable } from '@angular/core';\n"
                   "import {\n  OrderService,\n  CustomerService,\n  InvoiceService,\n  NotificationService,\n} from '../services';\n")
        usings = 'using System.Net.Http.Json;\nusing Microsoft.EntityFrameworkCore;\nusing Shop.Api.Data;\nusing Shop.Api.Dtos;\n'
        requires = ("const express = require('express');\nconst { validate } = require('../shared/validate');\n"
                    "let logger = require('../shared/logger')('orders');\nconst {\n  createOrder,\n} = require('../shared/orders');\n"
                    "require('dotenv').config();\n")
        joined = ("var express = require('express'),\n    path = require('path'),\n    helmet = require('helmet'),\n"
                  "    logger = require('../shared/logger'),\n    orders = require('../shared/orders');\n")
        modules = ('local json = require("cjson")\nlocal redis = require("resty.redis")\nlocal orders = require("shop.orders")\n'
                   'local limits = require("shop.limits")\n')
        services = 'builder.Services.AddScoped<I%s, %s>();\n'
        for path, text, added in (
                ('web/orders.ts', imports, imports), ('src/Orders.cs', usings, usings), ('api/orders.js', requires, requires),
                ('api/routes.js', joined, joined), ('src/orders.lua', modules, modules),
                ('src/Program.cs', ''.join(services % (name, name) for name in ('Orders', 'Invoices', 'Customers')),
                 ''.join(services % (name, name) for name in ('Suppliers', 'Products', 'Shipments'))),
                (SHARED, "RATES = load_rates('rates.csv', year)\nTOTALS = sum_rows(orders, currency='EUR')\n",
                 "RATES = load_rates('rates.csv', year)\nTOTALS = sum_rows(orders, currency='EUR')\n")):
            with self.subTest(path):
                found = searched({path: text}, {path: text, 'other/' + path: added})
                self.assertEqual([thing for thing in found if 'hits' in thing], [])

    def test_a_copied_condition_and_the_block_around_it_each_show_their_own_lines(self):
        guard = "    if order.total > MAX_TOTAL and region in CLOSED_REGIONS:\n        raise ClosedRegion(region, order.total)\n"
        second = ("    if order.owner not in ACTIVE_OWNERS:\n        warn_support(order.owner, order.number)\n"
                  "        raise UnknownOwner(order.owner, order.number)\n")
        longer = guard + ''.join('        %s(region, order.number)\n' % name for name in (
            'warn_owner', 'count_refusal', 'store_refusal', 'close_region'))
        rows = "    rows = load_rows(order, region)\n    rates = load_rates('rates.csv', order.year)\n"
        first = rows + '    total = sum(row.amount * rates[row.code] for row in rows)\n'
        last = "    store_total(order.number, total)\n    send_receipt(order.customer, total)\n    print_label(order.address, 'large')\n"
        steps, other = first + last, 'def close_order(order, region):\n'
        for name, block, expected in (('guard above', guard + steps, [[1, 2, 3], [1, 4, 5, 6, 7, 8]]),
                                      ('guard below', steps + guard, [[1, 8, 9], [1, 2, 3, 4, 5, 6]]),
                                      ('guard between', first + guard + last, [[1, 5, 6], [1, 2, 3, 4, 7, 8]]),
                                      ('long guard', longer + steps, [[1, 2, 3, 4, 5, 6], [1, 8, 9, 10, 11, 12]]),
                                      ('two guards', guard + second, [[1, 2, 3, 4, 5, 6]]),
                                      ('two lines beside the guard', guard + rows, [[1, 2, 3]])):
            with self.subTest(name):
                before = {SHARED: other + block, ORDERS: 'def export(order, region):\n    audit(order)\n'}
                found = [hit for thing in searched(before, {**before, ORDERS: before[ORDERS] + block}) for hit in thing.get('hits', [])]
                self.assertEqual({hit['at'] for hit in found}, {SHARED + ':1'})
                self.assertEqual([[int(row.split(':')[0]) for row in hit['excerpt']] for hit in found], expected)
        for above, below, expected in ((longer, second, [1, 2, 3, 8, 9, 10]), (second, longer, [1, 5, 6, 7, 8, 9])):
            with self.subTest('two guards in the other order', expected=expected):
                before = {SHARED: other + above + below, ORDERS: 'def export(order, region):\n    audit(order)\n'}
                found = searched(before, {**before, ORDERS: before[ORDERS] + below + above})
                self.assertEqual([[int(row.split(':')[0]) for row in hit['excerpt']] for thing in found for hit in thing.get('hits', [])],
                                 [expected])
        between = [''.join('    audit_%s%d(order)\n' % (part, step) for step in range(9)) for part in ('price', 'stock', 'owner')]
        for name, blocks, expected in (('each hunk its own', (guard, first, last, first), [3, 4, 4]),
                                       ('partly shown', (first, first + last), [4, 4]),
                                       ('one new line', (first, rows + last.splitlines(True)[0]), [5])):
            with self.subTest(name):
                before = {SHARED: other + guard + steps, ORDERS: 'def export(order, region):\n' + ''.join(between)}
                after = 'def export(order, region):\n' + ''.join(map(''.join, zip_longest(blocks, between, fillvalue='')))
                found = [thing for thing in searched(before, {**before, ORDERS: after}) if 'hits' in thing]
                self.assertEqual(len({thing['hunk'] for thing in found}), len(expected))
                self.assertEqual([len(hit['excerpt']) for thing in found for hit in thing['hits']], expected)
        with self.subTest('two new copies'):
            before = {path: 'def %s(order, region):\n    audit(order)\n' % name for path, name in ((SHARED, 'close'), (ORDERS, 'export'))}
            found = searched(before, {path: text + guard + steps for path, text in before.items()})
            self.assertEqual([hit['at'] for thing in found for hit in thing.get('hits', [])], [SHARED + ':1'] * 2)

    def test_a_local_arrow_function_is_a_place_of_its_own_and_a_one_line_lambda_is_not(self):
        body = ("    const total = rows.reduce((sum, row) => sum + row.price * row.count, 0);\n"
                "    await saveSummary({ total, country, items: rows.length });\n    closeDialog('summary', total);\n  };\n")
        hook = ('export function useCart(rows: Row[], country: string) {\n  const refresh = async () => {\n' + body
                + '%s  return refresh;\n}\n')
        copy = '  const submit = async () => {\n    log(rows);\n' + body
        self.assertEqual([hit['at'] for thing in searched({'web/cart.ts': hook % ''}, {'web/cart.ts': hook % copy})
                          for hit in thing.get('hits', [])], ['web/cart.ts:2'])
        method = 'public class %s\n{\n    public void Send(Order[] orders, string region)\n    {\n        _log.Started(region);\n%s    }\n}\n'
        steps = ('        var price = (Order order) => order.Net * order.Rate;\n'
                 '        var total = orders.Where(order => order.Region == region).Sum(price);\n'
                 '        _mail.SendTotal("orders-total", region, total);\n')
        before = {'src/Bill.cs': method % ('Bill', steps), 'src/Mail.cs': method % ('Mail', '')}
        self.assertEqual([hit['at'] for thing in searched(before, {**before, 'src/Mail.cs': method % ('Mail', steps)})
                          for hit in thing.get('hits', [])], ['src/Bill.cs:3'])

    def test_a_block_is_compared_with_the_method_it_was_pasted_into(self):
        steps = ("    rows = load_rows(order, region)\n    rates = load_rates('rates.csv', order.year)\n"
                 "    store_total(order.number, sum_rows(rows, rates))\n")
        text = 'def close_order(order, region):\n%s\n\ndef lock_order(order, region):\n%s'
        report = '    report(order)\n'
        for name, before, after, expected in (
                ('copied from the method above', (steps, report), (steps + report, report + steps), [ORDERS + ':1']),
                ('already in the same method', (report, steps),
                 (report + '    notify_owner(order.number, region)\n', steps + steps), [])):
            with self.subTest(name):
                self.assertEqual(len(diff_hunks([(ORDERS, text % before, text % after)], PATTERNS)), 1)
                found = searched({ORDERS: text % before}, {ORDERS: text % after})
                self.assertEqual([hit['at'] for thing in found for hit in thing.get('hits', [])], expected)

    def test_a_similar_name_is_a_hint_and_no_hit(self):
        code = 'def working_days_left(order):\n    return order.promised - order.spent\n'
        thing, = searched(*self.added(code))
        self.assertNotIn('hits', thing)
        self.assertEqual(thing['similar_names'], [SHARED + ':4 def working_days(start, end, holidays):'])

    def test_a_moved_function_repeats_nothing(self):
        after = {SHARED: 'SATURDAY = 5\n', ORDERS: 'ROWS = []\n\n\n' + WORKING_DAYS}
        self.assertEqual([thing for thing in searched(self.before, after) if 'hits' in thing], [])

    def test_test_files_neither_ask_nor_answer(self):
        before, after = self.added(COPIED, path='tests/test_export.py')
        self.assertEqual([thing for thing in searched(before, after) if 'hits' in thing], [])
        only_in_tests = {'tests/test_dates.py': WORKING_DAYS, ORDERS: 'ROWS = []\n'}
        self.assertEqual(hits(*self.added(COPIED, before=only_in_tests)), [])

    def test_only_code_is_searched_and_a_commented_line_is_no_code(self):
        for path, expected in (('src/orders/export.py', True), ('src/orders/export.cs', True), ('src/orders/export.lua', True),
                               ('src/logo.png', False), ('lib/pdf.dll', False), ('docs/export.md', False),
                               ('src/settings.json', False), ('src/api_pb2.py', False), ('src/Orders.csproj', False),
                               ('Directory.Build.props', False), ('build/Orders.targets', False), ('Orders.slnx', False),
                               ('build/all.proj', False)):
            with self.subTest(path):
                self.assertEqual(search.searched(path), expected)
        for path, text in ((SHARED, ''.join('#' + line.strip() + '\n' for line in WORKING_DAYS.splitlines())),
                           ('src/shared/dates.js', '/*\n' + WORKING_DAYS + '*/\n')):
            with self.subTest(path):
                self.assertEqual(hits(*self.added(COPIED, before={path: text, ORDERS: 'ROWS = []\n'})), [])

    def test_a_clean_change_adds_nothing_to_the_list(self):
        code = "def total(rows):\n    return sum(row.price * row.amount for row in rows)\n"
        before, after = self.added(code)
        hunks = diff_hunks([(ORDERS, before[ORDERS], after[ORDERS])], PATTERNS)
        things = count(hunks, PATTERNS)[0]
        self.assertTrue(things)
        self.assertEqual(existing_code(things, hunks, after, PATTERNS), things)

    def test_an_idiom_of_the_project_is_no_hit(self):
        line = '    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=COMPACT)\n'
        for places, expected in ((IDIOM_PLACES, 3), (IDIOM_PLACES + 1, 0)):
            before = {'src/part%d.py' % index: 'def encode%d(payload):\n' % index + line for index in range(places)}
            with self.subTest(places=places):
                self.assertEqual(len(hits(*self.added('def packed(payload):\n' + line, before=before))), expected)

    def test_a_block_copied_to_many_places_is_still_found(self):
        before = {'src/part%d.py' % index: WORKING_DAYS for index in range(IDIOM_PLACES + 1)}
        self.assertEqual(len(hits(*self.added(RENAMED, before=before))), search.MAX_HITS)

    def test_shared_literals_come_before_shared_calls(self):
        before = {'src/a.py': 'def first(row):\n    return trimmed(padded(row))\n',
                  'src/b.py': "def second():\n    return 'order-export', 'utf-8-sig'\n", ORDERS: 'ROWS = []\n'}
        code = "def order_file(rows):\n    return trimmed(padded(rows.head)), 'order-export', 'utf-8-sig', rows.tail\n"
        self.assertEqual([hit['at'] for hit in hits(*self.added(code, before=before))], ['src/b.py:1', 'src/a.py:1'])

    def test_repeated_lines_come_before_shared_literals(self):
        before = {'src/a.py': "def labels():\n    return 'net-amount', 'half-even', 'order-total'\n",
                  'src/b.py': "def order_total(rows):\n    total = summed(rows, 'net-amount', scale)\n"
                              "    return rounded(total, 'half-even')\n", ORDERS: 'ROWS = []\n'}
        code = ("def invoice_total(rows):\n    total = summed(rows, 'net-amount', scale)\n"
                "    checked(total, 'half-even')\n    return total, 'order-total'\n")
        self.assertEqual([hit['at'] for hit in hits(*self.added(code, before=before))][:1], ['src/b.py:1'])

    def test_error_handling_in_many_places_is_no_hit(self):
        steps = '    err = %s(order)\n    if err is not None:\n        return err\n'
        before = {'src/part%d.py' % index: 'def step%d(order):\n' % index + steps % ('one%d' % index) + steps % ('two%d' % index)
                  for index in range(IDIOM_PLACES)}
        self.assertEqual(hits(*self.added('def save(order):\n' + steps % 'validate' + steps % 'store', before=before)), [])

    def test_a_line_that_starts_like_a_comment_of_another_language_is_code(self):
        price = ('def net_price(order):\n    return (order.amount\n            * order.rate_for(order.region)\n'
                 '            * order.discount_for(order.month))\n')
        found, = hits(*self.added(price.replace('net_price', 'invoice_price'), before={SHARED: price, ORDERS: 'ROWS = []\n'}))
        self.assertIn('3: * order.rate_for(order.region)', found['excerpt'])

    def test_only_code_files_are_read(self):
        before, after = self.added(COPIED)
        hunks = diff_hunks([(ORDERS, before[ORDERS], after[ORDERS])], PATTERNS)
        with patch.object(search, 'read_corpus', return_value=SimpleNamespace(texts=after)) as read:
            things, _ = search.things_with_hits(Path('.'), hunks, [*after, 'src/logo.png', 'docs/export.md'], PATTERNS)
        self.assertEqual(list(read.call_args.args[1]), sorted(after))
        self.assertTrue([thing for thing in things if 'hits' in thing])


class GateTests(unittest.TestCase):
    places = [SHARED + ':4', 'src/shared/calendar.py:9']

    def gate(self, answers, owner=None):
        thing = {'hunk': ORDERS + '#1', 'kind': 'functions', 'line': 'def delivery_time(ordered, due, closed):',
                 'hits': [{'at': at, 'excerpt': []} for at in self.places]}
        plain = {'hunk': ORDERS + '#1', 'kind': 'conditions', 'line': 'if closed:'}
        entries = {ORDERS + '#1': {'owner_approval': owner}} if owner else {}
        with patch.object(sessions, '_payload', return_value={'hit_answers': answers}):
            return sessions.complexity_gate({}, [thing, plain], entries)

    def answer(self, at, fits=False, why='It counts calendar days for invoices.', item=1):
        return {'item': item, 'at': at, 'fits': fits, 'why': why}

    def test_every_hit_needs_the_reason_why_it_does_not_fit(self):
        settled = [self.answer(at) for at in self.places]
        self.assertEqual(self.gate(settled), ([], []))
        for name, answers in (('no answers', []), ('one hit left out', settled[:1]),
                              ('another item', [settled[0], self.answer(self.places[1], item=2)]),
                              ('blank reason', [settled[0], self.answer(self.places[1], why=' ')])):
            with self.subTest(name):
                found, _ = self.gate(answers)
                self.assertEqual(len(found), 2 if name == 'no answers' else 1)
                self.assertIn('repeats ' + self.places[1] + ': the check does not say why that place does not fit', found[-1])

    def test_a_hit_that_fits_is_a_finding_the_owner_can_decide(self):
        answers = [self.answer(self.places[0], fits=True, why='Same count, other names.'), self.answer(self.places[1])]
        found, _ = self.gate(answers)
        self.assertEqual(found, ['Complexity check: new functions in ' + ORDERS + '#1 repeats ' + self.places[0]
                                 + ': Same count, other names.'])
        quoted = {'ref': 'chat:owner-reply', 'quote': 'Keep both counts.'}
        self.assertEqual(self.gate(answers, owner=quoted), ([], found))

    def test_the_session_must_answer_each_hit_and_nothing_more_without_hits(self):
        base = {'type': 'object', 'properties': {}, 'required': []}
        thing = {'hunk': 'a#1', 'kind': 'functions', 'line': 'def f():'}
        fields = sessions.schema(base, sessions.COMPLEXITY, ['a#1'], ['R1'], [thing])['properties'].values()
        self.assertEqual({field.get('minItems', 0) for field in fields}, {0})
        repeated = {**thing, 'hits': [{'at': at, 'excerpt': []} for at in self.places]}
        schema = sessions.schema(base, sessions.COMPLEXITY, ['a#1'], ['R1'], [thing, repeated, repeated])
        self.assertIn('hit_answers', schema['required'])
        rows = schema['properties']['hit_answers']
        self.assertEqual((rows['minItems'], rows['maxItems']), (4, 4))
        self.assertEqual(rows['items']['properties']['at']['enum'], sorted(self.places))

    def test_each_new_thing_and_each_hunk_can_get_its_existing_equivalent(self):
        base = {'type': 'object', 'properties': {}, 'required': [], 'additionalProperties': False}
        things = [{'hunk': 'a#1', 'kind': 'functions', 'line': 'def %s():' % name} for name in ('code', 'day', 'state')]
        rows = [{'hunk_id': hunk, 'existing': 'src/shared/%s.py:3' % name, 'reason': 'Does the same.'}
                for hunk, name in (('a#1', 'code'), ('a#1', 'day'), ('a#1', 'state'), ('b#1', 'rows'))]
        payload = {'existing_alternatives': rows, 'workarounds': [], 'pattern_gaps': [], 'rejected_simplifications': []}
        for number, status in ((3, 'VALID'), (1, 'INVALID')):
            with self.subTest(new_things=number):
                schema = sessions.schema(base, sessions.COMPLEXITY, ['a#1', 'b#1'], ['R1'], things[:number])
                self.assertEqual(validate_payload(payload, schema)['status'], status)


@unittest.skipUnless(shutil.which('git'), 'git required')
class MergeCheckTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ase-existing-code-')
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.email', 'ci@example.invalid')
        self.git('config', 'user.name', 'ci')
        self.commit({SHARED: WORKING_DAYS, ORDERS: 'ROWS = []\n'})
        self.git('checkout', '-q', '-b', 'feature')

    def git(self, *args):
        subprocess.run(['git', '-C', str(self.repo), *args], check=True, capture_output=True)

    def commit(self, files):
        for path, text in files.items():
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text(text, encoding='utf-8', newline='\n')
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'Change')

    def repeated(self):
        result = ci_check.run(self.repo, 'main')
        self.assertEqual(result['status'], 'PASS', result)
        return [row for row in result['findings'] if row['check'].startswith('repeated_code')]

    def test_the_merge_check_names_the_repeated_code_without_a_task_and_does_not_fail(self):
        self.commit({ORDERS: 'ROWS = []\n\n\n' + RENAMED})
        finding, = self.repeated()
        self.assertEqual(finding['level'], 'INFO')
        self.assertEqual(finding['paths'], [ORDERS + ': def delivery_time(ordered, due, closed): repeats ' + SHARED
                                            + ':1 def working_days(start, end, holidays):'])

    def test_a_clean_change_and_a_moved_function_are_not_mentioned(self):
        self.commit({ORDERS: 'ROWS = []\n\n\ndef total(rows):\n    return sum(row.price * row.amount for row in rows)\n'})
        self.assertEqual(self.repeated(), [])
        self.commit({SHARED: 'SATURDAY = 5\n', 'src/shared/calendar.py': WORKING_DAYS})
        self.assertEqual(self.repeated(), [])

    def test_a_change_outside_the_code_does_not_read_the_repository(self):
        self.commit({'docs/orders.md': 'Orders are exported at night.\n'})
        with patch.object(search, 'read_corpus', side_effect=AssertionError('read')):
            hunks = diff_hunks([('docs/orders.md', None, 'Orders are exported at night.\n')], PATTERNS)
            self.assertEqual(search.things_with_hits(self.repo, hunks, ['docs/orders.md', SHARED], PATTERNS), ([], None))
        with patch('ase.review.existing_code.existing_code', side_effect=AssertionError('searched')):
            self.assertEqual(self.repeated(), [])

    def test_a_list_that_was_cut_is_said(self):
        self.commit({ORDERS: 'ROWS = []\n\n\n' + RENAMED})
        with patch('ase.review.complexity.MAX_ITEMS', 1):
            cut = self.repeated()[-1]
        self.assertEqual((cut['level'], cut['check']), ('INFO', 'repeated_code_not_checked'))
        self.assertIn('the first 1 of 2 new things', cut['message'])

    def test_a_search_that_cannot_run_is_said_and_does_not_fail(self):
        self.commit({ORDERS: 'ROWS = []\n\n\n' + RENAMED})
        with patch.object(ci_check, 'repeated_code', side_effect=IndexError('unreadable tree')):
            finding, = self.repeated()
        self.assertEqual((finding['level'], finding['check']), ('INFO', 'repeated_code_not_checked'))
        self.assertIn('unreadable tree', finding['message'])


class ManagedTaskTests(GateFixture):
    helper, copy = 'shared/dates.py', 'alpha/delivery.py'

    def setUp(self):
        super().setUp()
        self.run_git(self.repo, 'checkout', '-q', 'master')
        (self.repo / 'shared').mkdir()
        (self.repo / self.helper).write_text(WORKING_DAYS, encoding='utf-8', newline='\n')
        self.run_git(self.repo, 'add', '-A')
        self.run_git(self.repo, 'commit', '-q', '-m', 'Count working days')
        self.run_git(self.repo, 'push', '-q', 'origin', 'master')
        self.run_git(self.repo, 'checkout', '-q', 'feature/rename')
        self.run_git(self.repo, 'rebase', '-q', 'master')

    def add_copy(self):
        (self.repo / self.copy).write_text(RENAMED, encoding='utf-8', newline='\n')

    def verify(self, task_id, *, fits=False):
        def seam(receipt, **kwargs):
            return {**verify_receipt(receipt, **kwargs), 'evidence_kind': 'independent_cli'}

        def started(context, task, planned, timeout, **more):
            self.sessions += [label for label, _, _ in planned]
            return run_sessions(context, task, planned, timeout, **more)
        self.sessions, run_sessions = [], service._run_sessions
        (self.base / 'provider').mkdir(exist_ok=True)
        if fits:
            (self.base / 'provider' / 'fits').write_text('', encoding='utf-8')
        with patch.object(test_review_packet, 'PROVIDER', ANSWERING_PROVIDER), \
                patch.object(service, '_run_sessions', new=started), \
                patch('ase.gates.verify_receipt', side_effect=seam), patched_verify_receipt(side_effect=seam):
            return PacketFixture.controller(self, task_id).verify(task_id)

    def handoff(self, kind, key):
        receipt = read_record(self.store.db, kind, key)['payload']
        return json.loads(Path(receipt['artifacts']['request']['path']).read_text(encoding='utf-8'))['handoff']

    def test_the_hunk_list_and_the_session_request_show_the_code_a_new_function_repeats(self):
        self.approve('rp', blind_review=dict(blind.POLICY))
        self.add_copy()
        listed = {row['id'].split('#')[0]: row['existing_code'] for row in self.command('hunks', 'rp')['hunks']}
        thing, = listed.pop('src/svc/' + self.copy)
        self.assertEqual([hit['at'] for hit in thing['hits']], ['src/svc/' + self.helper + ':1'])
        self.assertEqual(set(map(len, listed.values())), {0})
        verdict = self.verify('rp')
        receipt = read_record(self.store.db, 'verification_justification', sessions.key('rp', None, sessions.COMPLEXITY))['payload']
        request = json.loads(Path(receipt['artifacts']['request']['path']).read_text(encoding='utf-8'))
        self.assertIn(thing, request['handoff']['new_things'])
        for reviewed in (self.handoff('verification_blind', blind.key('rp', None)), self.handoff('verification', 'rp:review')):
            self.assertEqual(reviewed['new_things'], [thing])
            self.assertIn('handoff.new_things lists the added code that a script found repeated', reviewed['instruction'])
        self.assertNotIn('new_things', self.handoff('verification', 'rp:ac'))
        self.assertEqual(request['schema']['properties']['hit_answers']['minItems'], 1)
        self.assertEqual(verdict['change_justification']['open_findings'], [])
        self.assertTrue([reason for reason in verdict['reasons'] if reason.startswith('Ticket-author view: question 1')])
        self.assertEqual(self.sessions, [blind.LABEL, *sessions.LABELS.values(), 'ac', 'review'])

    def test_each_review_part_gets_the_places_found_for_its_own_files(self):
        parts = [{'id': folder, 'resources': ['src/svc/' + folder]} for folder in test_review_packet.FOLDERS]
        self.approve('sp', review_packet={'version': 1, 'changed_files': 'diff_context', 'context_lines': 5, 'parts': parts})
        self.add_copy()
        self.verify('sp')
        handoffs = {part['id']: self.handoff('verification_part', part_key('sp', None, part['id'])) for part in parts}
        thing, = handoffs['alpha']['new_things']
        self.assertEqual([hit['at'] for hit in thing['hits']], ['src/svc/' + self.helper + ':1'])
        self.assertEqual({part: handoff['new_things'] for part, handoff in handoffs.items() if part != 'alpha'},
                         {folder: [] for folder in test_review_packet.FOLDERS if folder != 'alpha'})
        for handoff in handoffs.values():
            self.assertIn('it does not read styles, tests,', handoff['instruction'])

    def test_the_session_and_the_hunk_list_say_when_the_list_was_cut(self):
        self.approve('ct')
        self.add_copy()
        with patch('ase.review.complexity.MAX_ITEMS', 1):
            listed = self.command('hunks', 'ct')
            self.verify('ct')
        handoff = self.handoff('verification_justification', sessions.key('ct', None, sessions.COMPLEXITY))
        self.assertEqual(len(handoff['new_things']), 1)
        self.assertRegex(listed['existing_code_cut'], r'^Only the first 1 of \d+ new things')
        self.assertTrue(handoff['new_things_cut'].startswith(listed['existing_code_cut']))
        self.assertEqual(self.handoff('verification', 'ct:review')['new_things_cut'], listed['existing_code_cut'])

    def test_open_justification_findings_stop_before_the_other_sessions_start(self):
        self.approve('st')
        self.add_copy()
        verdict = self.verify('st', fits=True)
        self.assertEqual(verdict['status'], 'REJECTED')
        finding, = verdict['change_justification']['open_findings']
        self.assertIn('repeats src/svc/' + self.helper + ':1: Scripted answer.', finding)
        self.assertIn('ase task verify st', verdict['next_action'])
        with patch('ase.review.existing_code.existing_code', side_effect=AssertionError('the gate judges what the session saw')):
            self.assertIn(finding, self.gate_at_protocol_boundary('st')['rejected_reasons'])
        self.assertEqual(self.sessions, list(sessions.LABELS.values()))


if __name__ == '__main__':
    unittest.main()
