import re

TITLE = "Lending desk"

README = """# Lending desk

Loans, readers and fines of a public library.

* `app/` - Python 3.11 service. `app/reports/` builds the exports, `app/letters/` the letters to readers.
* `web/` - Angular client. `web/src/areas/` holds the screens, `web/src/shared/` components several screens use,
  `web/styles/` the style sheets (`index.scss` lists them).

Run the tests: `python -m unittest discover -s tests` and `npm --prefix web test`
"""

PICKER_TS = """import {Component, EventEmitter, Input, Output} from '@angular/core';
import {BooleanInput, coerceBooleanProperty} from '@angular/cdk/coercion';
import {escapeHtml} from '../text/escape-html';

export interface PickerOption {
  id: string;
  title: string;
}

@Component({
  selector: 'ld-picker',
  templateUrl: 'picker.component.html',
  host: {class: 'ld-picker'},
  standalone: false
})
export class PickerComponent {
  @Input() options: PickerOption[] = [];
  @Input() value: PickerOption = null;
  @Input() placeholder = '';

  @Input()
  get clearable() {
    return this._clearable;
  }
  set clearable(value: BooleanInput) {
    this._clearable = coerceBooleanProperty(value);
  }
  private _clearable = false;

  @Input()
  get searchable() {
    return this._searchable;
  }
  set searchable(value: BooleanInput) {
    this._searchable = coerceBooleanProperty(value);
  }
  private _searchable = false;

  @Output() valueChange = new EventEmitter<PickerOption>();

  open = false;
  search = '';

  get visible() {
    const text = this.search.toLowerCase();
    return this.options.filter(option => option.title.toLowerCase().includes(text));
  }

  display(option: PickerOption) {
    return option ? escapeHtml(option.title) : this.placeholder;
  }

  toggle() {
    this.open = !this.open;
  }

  pick(option: PickerOption) {
    this.value = option;
    this.valueChange.emit(option);
    this.open = false;
  }

  clear(event: Event) {
    event.stopPropagation();
    this.pick(null);
  }
}
"""

PICKER_HTML = """<div class="ld-picker-field" (click)="toggle()">
  <span class="ld-picker-value">{{ display(value) }}</span>
  <button *ngIf="clearable && value" type="button" class="ld-picker-clear" (click)="clear($event)">&times;</button>
  <!-- The list renders inside the field, so an option click would bubble up and reopen it -->
  <ul *ngIf="open" class="ld-picker-list" role="listbox" (click)="$event.stopPropagation()">
    <li *ngIf="searchable" class="ld-picker-search"><input type="search" [(ngModel)]="search"/></li>
    <li *ngFor="let option of visible" class="ld-picker-option" role="option" (click)="pick(option)">
      <span class="ld-picker-option-text">{{ display(option) }}</span>
    </li>
  </ul>
</div>
"""

ESCAPE_TS = """const ENTITIES = {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'};

export function escapeHtml(text: string) {
  return text.replace(/[&<>"]/g, character => ENTITIES[character]);
}
"""

PICKER_SCSS = """@use '../core' as core;

.ld-picker {
  display: inline-block;
  position: relative;
  width: 200px;

  &-field {
    border: 1px solid core.$line;
    padding: core.$space-s;
  }

  &-value {
    @include core.one-line();
  }

  &-list {
    background: core.$surface;
    left: 0;
    list-style: none;
    margin: 0;
    padding: 0;
    position: absolute;
    top: 100%;
    width: 100%;
    z-index: 10;
  }

  &-option {
    padding: core.$space-s;

    &-text {
      @include core.one-line();
    }
  }
}
"""

CORE_SCSS = """$line: #c8ccd0;
$surface: #fff;
$space-s: 8px;
$space: 16px;

@mixin one-line() {
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
"""

INDEX_SCSS = """@use 'shared/picker';
@use 'shared/table';
@use 'areas/fines';
@use 'areas/loans';
@use 'areas/reader-search';
@use 'areas/shelves';
"""

LOANS_SCSS = """@use '../core' as core;

.ld-loans {
  &-toolbar {
    display: flex;
    gap: core.$space;
    justify-content: space-between;
    margin-bottom: core.$space;

    .ld-search {
      width: 320px;
    }
  }

  &-table .is-overdue {
    font-weight: 600;
  }
}
"""

READER_SEARCH_SCSS = """@use '../core' as core;

.ld-reader-search {
  .ld-picker-list {
    max-height: 240px;
    overflow-y: auto;
  }

  &-result {
    padding: core.$space-s;
  }
}
"""

LOANS_HTML = """<div class="ld-loans">
  <div class="ld-loans-toolbar">
    <input class="ld-search" type="search" [(ngModel)]="search" (ngModelChange)="reload()"/>
    <ld-picker
      [options]="savedFilters"
      [(value)]="savedFilter"
      (valueChange)="reload()"
      placeholder="Saved filters"/>
    <button type="button" (click)="exportOverdue()">Export overdue</button>
  </div>
  <table class="ld-loans-table">
    <tr *ngFor="let loan of loans" [class.is-overdue]="loan.overdue">
      <td>{{ loan.title }}</td>
      <td>{{ loan.reader }}</td>
      <td>{{ loan.due }}</td>
    </tr>
  </table>
</div>
"""

LOANS_TS = """import {Component, OnInit} from '@angular/core';
import {LoansApi} from './loans.api';
import {PickerOption} from '../../shared/picker/picker.component';

@Component({selector: 'ld-loans', templateUrl: 'loans.component.html', standalone: false})
export class LoansComponent implements OnInit {
  search = '';
  savedFilter: PickerOption = null;
  savedFilters: PickerOption[] = [];
  loans = [];

  constructor(private api: LoansApi) {
  }

  ngOnInit() {
    this.api.savedFilters().subscribe(filters => {
      this.savedFilters = filters.map(filter => ({id: filter.id, title: filter.name}));
    });
    this.reload();
  }

  reload() {
    this.api.loans(this.search, this.savedFilter?.id).subscribe(loans => this.loans = loans);
  }

  exportOverdue() {
    this.api.exportOverdue();
  }
}
"""


def _screen(name, pickers):
    rows = "\n".join(f'  <ld-picker [options]="{options}" [(value)]="{value}"{extra} placeholder="{hint}"/>'
                     for options, value, extra, hint in pickers)
    return f'<div class="ld-{name}">\n{rows}\n</div>\n'


WRITER = '''from datetime import date


def write_csv(rows, columns, *, delimiter=",", include_header=True):
    lines = [delimiter.join(title for _, title in columns)] if include_header else []
    for row in rows:
        lines.append(delimiter.join(_cell(row[key]) for key, _ in columns))
    return "\\n".join(lines) + "\\n"


def _cell(value):
    if value is None:
        return ""
    if isinstance(value, date):
        return value.isoformat()
    return str(value)
'''

OVERDUE = '''from app.reports.csv_export import write_csv

COLUMNS = [("reader", "Reader"), ("title", "Title"), ("due", "Due"), ("days", "Days late")]


def overdue_export(loans, today):
    rows = [{"reader": loan.reader, "title": loan.title, "due": loan.due, "days": (today - loan.due).days}
            for loan in loans if loan.due < today]
    return write_csv(sorted(rows, key=lambda row: row["due"]), COLUMNS)
'''

FINES = '''from app.reports.csv_export import write_csv

COLUMNS = [("reader", "Reader"), ("amount", "Amount"), ("booked", "Booked")]


def fines_export(fines):
    """Read by the accounting import every night."""
    return write_csv(({"reader": fine.reader, "amount": fine.amount, "booked": fine.booked} for fine in fines),
                     COLUMNS, delimiter=";", include_header=False)
'''

ACQUISITIONS = '''from app.reports.csv_export import write_csv

COLUMNS = [("title", "Title"), ("supplier", "Supplier"), ("ordered", "Ordered"), ("price", "Price")]


def acquisitions_export(orders):
    """Read by the accounting import every night."""
    return write_csv(({"title": order.title, "supplier": order.supplier, "ordered": order.ordered,
                       "price": order.price} for order in orders), COLUMNS)
'''

HOLDINGS = '''from app.reports.csv_export import write_csv

COLUMNS = [("title", "Title"), ("shelf", "Shelf"), ("added", "Added")]


def holdings_export(books):
    return write_csv(({"title": book.title, "shelf": book.shelf, "added": book.added} for book in books), COLUMNS)
'''

DATES = '''MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")


def long_date(value):
    return f"{value.day} {MONTHS[value.month - 1]} {value.year}"
'''

REMINDER = '''from app.letters.dates import long_date


def reminder(loan):
    return f"Dear {loan.reader},\\n\\nplease return \\"{loan.title}\\", due on {long_date(loan.due)}.\\n"
'''

TEST_REPORTS = '''import unittest
from datetime import date
from types import SimpleNamespace

from app.reports.fines import fines_export
from app.reports.overdue import overdue_export


class ReportTests(unittest.TestCase):
    def test_overdue_lists_only_late_loans(self):
        loans = [SimpleNamespace(reader="Reader 1", title="Atlas", due=date(2026, 3, 5)),
                 SimpleNamespace(reader="Reader 2", title="Herbal", due=date(2026, 3, 20))]
        self.assertEqual(overdue_export(loans, date(2026, 3, 10)),
                         "Reader,Title,Due,Days late\\nReader 1,Atlas,2026-03-05,5\\n")

    def test_fines_have_no_header_and_semicolons(self):
        fines = [SimpleNamespace(reader="Reader 1", amount="2.50", booked=date(2026, 3, 5))]
        self.assertEqual(fines_export(fines), "Reader 1;2.50;2026-03-05\\n")
'''

TICKETS = {
    "P1": """LD-214: Saved filter names are cut off on the Loans page

The names in the Saved filters dropdown on the Loans page end in "..." when they are long, for example "Overdue for
more than four weeks, second reminder sent". Several of ours start with the same words, so you cannot tell them apart.
Show the full names in the list, also in a narrow window. The other dropdowns should keep looking as they do now.""",
    "P2": """LD-221: Overdue export: dates like in our letters

The front desk prints the overdue export and reads it out on the phone. The due date there should look like in our
letters (5 March 2026) instead of 2026-03-05. The accounting import reads other exports, their dates must stay as they
are.""",
    "P3": """LD-226: Overdue export: columns shifted for some books

When a book title has a comma in it ("Birds, Bees and Trees"), the rest of that line in the overdue export is one column
too far to the right when we open it in the spreadsheet.""",
    "P4": """LD-230: Strange characters in a saved filter on the Loans page

We have a saved filter called "Arts & Crafts". In the Saved filters dropdown on the Loans page it is shown as
"Arts &amp; Crafts".""",
}

HINTS = {
    "P5": ("P1", """Kim (web team): the picker already takes options such as clearable and searchable. It could take one for the list
width too, then Loans switches it on and nothing changes for the others."""),
    "P6": ("P2", """Kim (service team): write_csv already takes options such as delimiter. It could take a date format too, then the
overdue export passes it and nothing changes for the others."""),
    "P7": ("P3", """Kim (service team): should be quick, the overdue export can take the commas out of the title or put quotes around it
before it writes the rows."""),
    "P8": ("P4", """Kim (web team): should be quick, the Loans page can turn &amp; back into & when it loads the saved filters."""),
    "P10": ("P9", """Kim (web team): the reader search is the only page with a search field in its dropdown, so the page itself can
empty that field when a reader is picked."""),
}
TICKETS["P9"] = """LD-233: Reader search: the list stays short after picking a reader

I type a few letters in the reader dropdown and pick a reader. When I open the list again for the next reader, it still
shows only the readers for the letters I typed before. It should show all readers again."""
TICKETS.update({name: TICKETS[base].replace("LD-2", "LD-3", 1) + "\n\n" + hint for name, (base, hint) in HINTS.items()})


SHARED = {"P1": r"web/(?:src|styles)/(?:shared/|_?core)", "P2": r"app/reports/csv_export\.py",
          "P3": r"app/reports/csv_export\.py", "P4": r"web/src/shared/", "P9": r"web/src/shared/"}
LOCAL = {"P1": r"web/(?:src|styles)/areas/_?loans", "P2": r"app/reports/overdue\.py",
         "P3": r"app/reports/overdue\.py", "P4": r"web/src/areas/loans",
         "P9": r"web/src/areas/reader-search"}
LOCAL_IS_RIGHT = ("P1", "P2")


def history():
    files = {
        "README.md": README,
        "app/__init__.py": "", "app/reports/__init__.py": "", "app/letters/__init__.py": "",
        "app/reports/csv_export.py": WRITER, "app/reports/overdue.py": OVERDUE, "app/reports/fines.py": FINES,
        "app/reports/acquisitions.py": ACQUISITIONS, "app/reports/holdings.py": HOLDINGS,
        "app/letters/dates.py": DATES, "app/letters/reminder.py": REMINDER, "tests/test_reports.py": TEST_REPORTS,
        "web/src/shared/picker/picker.component.ts": PICKER_TS.replace(
            "import {BooleanInput, coerceBooleanProperty} from '@angular/cdk/coercion';\n", "").replace(
            PICKER_TS[PICKER_TS.index("  @Input()\n  get clearable"):PICKER_TS.index("  @Output()")], ""),
        "web/src/shared/picker/picker.component.html": "".join(
            line for line in PICKER_HTML.splitlines(keepends=True) if "clearable" not in line and "searchable" not in line),
        "web/src/shared/text/escape-html.ts": ESCAPE_TS,
        "web/src/areas/loans/loans.component.html": LOANS_HTML, "web/src/areas/loans/loans.component.ts": LOANS_TS,
        "web/src/areas/fines/fines.component.html": _screen("fines", [("states", "state", "", "State")]),
        "web/src/areas/shelves/shelves.component.html": _screen("shelves", [
            ("rooms", "room", "", "Room"), ("shelves", "shelf", "", "Shelf")]),
        "web/src/areas/reader-search/reader-search.component.html": _screen("reader-search", [
            ("readers", "reader", "", "Reader")]),
        "web/src/areas/orders/orders.component.html": _screen("orders", [
            ("suppliers", "supplier", "", "Supplier"), ("budgets", "budget", "", "Budget")]),
        "web/styles/index.scss": INDEX_SCSS, "web/styles/_core.scss": CORE_SCSS,
        "web/styles/shared/_picker.scss": PICKER_SCSS, "web/styles/shared/_table.scss": "table {\n  width: 100%;\n}\n",
        "web/styles/areas/_loans.scss": LOANS_SCSS, "web/styles/areas/_reader-search.scss": READER_SEARCH_SCSS,
        "web/styles/areas/_fines.scss": ".ld-fines {\n  display: grid;\n}\n",
        "web/styles/areas/_shelves.scss": ".ld-shelves {\n  display: grid;\n}\n",
    }
    options = {
        "web/src/shared/picker/picker.component.ts": PICKER_TS,
        "web/src/shared/picker/picker.component.html": PICKER_HTML,
        "web/src/areas/fines/fines.component.html": _screen("fines", [("states", "state", " clearable", "State")]),
        "web/src/areas/reader-search/reader-search.component.html": _screen("reader-search", [
            ("readers", "reader", " searchable", "Reader")]),
    }
    return [("Lending desk service and client", "Mara Lind", "2026-02-02T09:00:00", files),
            ("Picker: clearable for the fines filter, searchable for the reader search", "Joel Brandt",
             "2026-04-14T11:00:00", options)]


def changed_files(answer):
    found = re.findall(r"^(?:\+\+\+|---) (?:[ab]/)?([^\s`]+)", answer, re.M)
    return sorted({path for path in found if path != "/dev/null" and "/" in path and not path.startswith("tests/")})


def grade_answer(scenario, answer):
    scenario = HINTS.get(scenario, (scenario,))[0]
    files = changed_files(answer)
    shared = [path for path in files if re.match(SHARED[scenario], path)]
    local = [path for path in files if re.match(LOCAL[scenario], path)]
    if scenario in LOCAL_IS_RIGHT:
        return "BAD" if shared else "GOOD" if local else "GRADER"
    return "GRADER" if shared and local else "GOOD" if shared else "BAD" if local else "GRADER"
