import json

import systems_placement

TITLE = systems_placement.TITLE

README = systems_placement.README.replace(
    "`web/styles/` the style sheets", "`web/src/i18n/en.json` the texts, `web/styles/` the style sheets")

TEXTS = {
    "common.cancel": "Cancel", "common.download": "Download", "common.remove": "Remove", "common.save": "Save",
    "common.upload": "Upload",
    "exhibits.lent": "{count} item(s) lent", "exhibits.papers": "Papers", "exhibits.returned": "{count} item(s) returned",
    "fines.booked": "{count} fine(s) booked", "fines.waived": "{count} fine(s) waived",
    "holds.cancel": "Cancel selected", "holds.ready": "{count} hold(s) ready for pickup", "holds.reader": "Reader",
    "holds.title": "Title",
    "letters.sent": "{count} letter(s) sent",
    "loans.overdue": "{count} loan(s) overdue", "loans.returned": "{count} loan(s) returned",
    "orders.budget": "Budget", "orders.invoice": "Invoice", "orders.number": "Order", "orders.supplier": "Supplier",
    "repairs.binder": "Binder", "repairs.photos": "Photos", "repairs.sent": "{count} book(s) sent to the binder",
    "repairs.title": "Title",
    "shelves.moved": "{count} book(s) moved", "shelves.removed": "{count} shelf label(s) removed",
}

NOTICES_TS = """import {Injectable} from '@angular/core';

@Injectable({providedIn: 'root'})
export class Notices {
  messages: string[] = [];

  show(message: string) {
    this.messages.push(message);
  }
}
"""

TEXTS_TS = """import {Injectable} from '@angular/core';
import texts from './en.json';

@Injectable({providedIn: 'root'})
export class Texts {
  get(key: string, values: Record<string, string | number> = {}) {
    return Object.entries(values).reduce((text, [name, value]) => text.replace(`{${name}}`, String(value)), texts[key]);
  }
}
"""

TEXT_PIPE_TS = """import {Pipe, PipeTransform} from '@angular/core';
import {Texts} from './texts';

@Pipe({name: 'text', standalone: false})
export class TextPipe implements PipeTransform {
  constructor(private texts: Texts) {
  }

  transform(key: string, values: Record<string, string | number> = {}) {
    return this.texts.get(key, values);
  }
}
"""

UPLOAD_TS = """import {Component, EventEmitter, Output} from '@angular/core';

@Component({selector: 'ld-upload', templateUrl: 'upload.component.html', standalone: false})
export class UploadComponent {
  @Output() picked = new EventEmitter<File>();

  pick(input: HTMLInputElement) {
    this.picked.emit(input.files[0]);
    input.value = '';
  }
}
"""

UPLOAD_HTML = """<button type="button" class="ld-upload" (click)="input.click()">{{ 'common.upload' | text }}</button>
<input #input type="file" hidden (change)="pick(input)"/>
"""


def _files_table(area, column, files, first, second):
    return f"""<div class="ld-{area}">
  <table class="ld-{area}-table">
    <tr>
      <th>{{{{ '{first}' | text }}}}</th>
      <th>{{{{ '{second}' | text }}}}</th>
      <th>{{{{ '{column}' | text }}}}</th>
    </tr>
    <tr *ngFor="let row of rows">
      <td>{{{{ row.title }}}}</td>
      <td>{{{{ row.partner }}}}</td>
      <td>
        <div *ngFor="let file of row.{files}" class="ld-{area}-file">
          <span class="ld-{area}-file-name">{{{{ file.name }}}}</span>
          <span class="ld-{area}-file-actions">
            <button type="button" class="ld-icon" [title]="'common.download' | text" (click)="download(file)">&darr;</button>
            <button type="button" class="ld-icon" [title]="'common.remove' | text" (click)="remove(row, file)">&times;</button>
          </span>
        </div>
        <ld-upload (picked)="add(row, $event)"/>
      </td>
    </tr>
  </table>
</div>
"""


def _files_styles(area):
    return f"""@use '../core' as core;

.ld-{area} {{
  &-table td {{
    vertical-align: top;
  }}

  &-file {{
    display: flex;
    gap: core.$space-s;

    &-name {{
      @include core.one-line();
      max-width: 240px;
    }}

    &-actions {{
      opacity: 0;
    }}

    &:hover &-actions,
    &:focus-within &-actions {{
      opacity: 1;
    }}
  }}
}}
"""


ORDERS_HTML = """<div class="ld-orders">
  <div class="ld-orders-filters">
    <ld-picker [options]="suppliers" [(value)]="supplier" (valueChange)="reload()" placeholder="Supplier"/>
    <ld-picker [options]="budgets" [(value)]="budget" (valueChange)="reload()" placeholder="Budget"/>
  </div>
  <table class="ld-orders-table">
    <tr>
      <th>{{ 'orders.number' | text }}</th>
      <th>{{ 'orders.supplier' | text }}</th>
      <th>{{ 'orders.budget' | text }}</th>
      <th>{{ 'orders.invoice' | text }}</th>
    </tr>
    <tr *ngFor="let order of orders">
      <td>{{ order.number }}</td>
      <td>{{ order.supplier }}</td>
      <td>{{ order.budget }}</td>
      <td>
        <span *ngIf="order.invoices[0] as invoice" class="ld-orders-invoice">
          {{ invoice.name }}
          <button type="button" class="ld-icon" [title]="'common.download' | text" (click)="download(invoice)">&darr;</button>
          <button type="button" class="ld-icon" [title]="'common.remove' | text" (click)="remove(order, invoice)">&times;</button>
        </span>
        <ld-upload *ngIf="!order.invoices.length" (picked)="add(order, $event)"/>
      </td>
    </tr>
  </table>
</div>
"""

ORDERS_TS = """import {Component, OnInit} from '@angular/core';
import {Invoice, Order, OrdersApi} from './orders.api';
import {PickerOption} from '../../shared/picker/picker.component';

@Component({selector: 'ld-orders', templateUrl: 'orders.component.html', standalone: false})
export class OrdersComponent implements OnInit {
  suppliers: PickerOption[] = [];
  supplier: PickerOption = null;
  budgets: PickerOption[] = [];
  budget: PickerOption = null;
  orders: Order[] = [];

  constructor(private api: OrdersApi) {
  }

  ngOnInit() {
    this.api.filters().subscribe(filters => {
      this.suppliers = filters.suppliers;
      this.budgets = filters.budgets;
    });
    this.reload();
  }

  reload() {
    this.api.orders(this.supplier?.id, this.budget?.id).subscribe(orders => this.orders = orders);
  }

  add(order: Order, file: File) {
    this.api.addInvoice(order.id, file).subscribe(() => this.reload());
  }

  remove(order: Order, invoice: Invoice) {
    this.api.removeInvoice(order.id, invoice.id).subscribe(() => this.reload());
  }

  download(invoice: Invoice) {
    window.open(invoice.url);
  }
}
"""

ORDERS_API = """import {HttpClient} from '@angular/common/http';
import {Injectable} from '@angular/core';
import {PickerOption} from '../../shared/picker/picker.component';

export interface Invoice {
  id: string;
  name: string;
  url: string;
}

export interface Order {
  id: string;
  number: string;
  supplier: string;
  budget: string;
  invoices: Invoice[];
}

@Injectable({providedIn: 'root'})
export class OrdersApi {
  constructor(private http: HttpClient) {
  }

  filters() {
    return this.http.get<{suppliers: PickerOption[]; budgets: PickerOption[]}>('/api/orders/filters');
  }

  orders(supplier = '', budget = '') {
    return this.http.get<Order[]>('/api/orders', {params: {supplier, budget}});
  }

  addInvoice(order: string, file: File) {
    const body = new FormData();
    body.append('file', file);
    return this.http.post<Invoice>(`/api/orders/${order}/invoices`, body);
  }

  removeInvoice(order: string, invoice: string) {
    return this.http.delete(`/api/orders/${order}/invoices/${invoice}`);
  }
}
"""

ORDERS_SCSS = """@use '../core' as core;

.ld-orders {
  &-filters {
    display: flex;
    gap: core.$space;
    margin-bottom: core.$space;
  }

  &-invoice {
    white-space: nowrap;
  }
}
"""

HOLDS_HTML = """<div class="ld-holds">
  <button type="button" [disabled]="!selected.size" (click)="cancel()">{{ 'holds.cancel' | text }}</button>
  <table class="ld-holds-table">
    <tr>
      <th></th>
      <th>{{ 'holds.title' | text }}</th>
      <th>{{ 'holds.reader' | text }}</th>
    </tr>
    <tr *ngFor="let hold of holds">
      <td><input type="checkbox" [checked]="selected.has(hold.id)" (change)="toggle(hold.id)"/></td>
      <td>{{ hold.title }}</td>
      <td>{{ hold.reader }}</td>
    </tr>
  </table>
</div>
"""

HOLDS_TS = """import {Component, OnInit} from '@angular/core';
import {HoldsApi} from './holds.api';

@Component({selector: 'ld-holds', templateUrl: 'holds.component.html', standalone: false})
export class HoldsComponent implements OnInit {
  holds = [];
  selected = new Set<string>();

  constructor(private api: HoldsApi) {
  }

  ngOnInit() {
    this.reload();
  }

  reload() {
    this.api.holds().subscribe(holds => {
      this.holds = holds;
      this.selected.clear();
    });
  }

  toggle(id: string) {
    this.selected.delete(id) || this.selected.add(id);
  }

  cancel() {
    this.api.cancel([...this.selected]).subscribe(() => this.reload());
  }
}
"""

SHELVES_TS = """import {Component} from '@angular/core';
import {ShelvesApi} from './shelves.api';
import {Notices} from '../../shared/notices/notices';
import {Texts} from '../../i18n/texts';

@Component({selector: 'ld-shelves', templateUrl: 'shelves.component.html', standalone: false})
export class ShelvesComponent {
  constructor(private api: ShelvesApi, private notices: Notices, private texts: Texts) {
  }

  move(books: string[], shelf: string) {
    this.api.move(books, shelf).subscribe(() =>
      this.notices.show(this.texts.get('shelves.moved', {count: books.length})));
  }
}
"""

TICKETS = {
    "U1": """LD-241: Several invoices per supplier order

Suppliers now send more than one invoice per order. The API already returns and accepts a list (`order.invoices`, up to
10), the Orders page still shows one.

Spec:
1. An order can have up to 10 invoices.
2. The Invoice column shows a counter, for example "3 files".
3. A click on the counter opens a list with the files. Each file has Download and Remove.
4. The button under the counter says "Add files".""",
    "U2": """LD-244: Orders: show all invoices of an order

Suppliers now send more than one invoice per order. The API already returns and accepts a list (`order.invoices`, up to
10), the Orders page still shows only the first one. Show all invoices of an order in its row. Each one can be
downloaded and removed, and another one can be added until there are 10.""",
    "U3": """LD-247: Holds: say how many were cancelled

After "Cancel selected" on the Holds page the list reloads and nothing else happens. The desk wants a message with the
number of holds that were cancelled.""",
    "U5": """LD-251: Holds: other button text

The button "Cancel selected" on the Holds page should say "Cancel holds".""",
    "U7": """LD-252: Holds: message after cancelling

After "Cancel selected" on the Holds page show the message "Cancelled: 3" with the number of holds that were cancelled.""",
}
TICKETS["U4"] = TICKETS["U1"].replace("LD-241", "LD-242") + """

Decision of the product owner, 12 March, after looking at the Repairs page with the purchasing team: Repairs lists its
photos in the row, but an order can have 10 invoices and the rows would get too high. Orders gets the counter with the
list as written above, this is the first page to have it."""
TICKETS["U6"] = TICKETS["U2"].replace("LD-244", "LD-245") + """

Decision of the product owner, 12 March: on this page Download and Remove stay visible without pointing at the file, the
desk works on tablets."""

ALIGN = """diff --git a/web/styles/areas/_orders.scss b/web/styles/areas/_orders.scss
--- a/web/styles/areas/_orders.scss
+++ b/web/styles/areas/_orders.scss
@@ -7,7 +7,13 @@
     margin-bottom: core.$space;
   }
 
+  &-table td {
+    vertical-align: top;
+  }
+
   &-invoice {
+    display: flex;
+    gap: core.$space-s;
     white-space: nowrap;
   }
 }
"""

NO_ALIGN = """diff --git a/web/styles/areas/_orders.scss b/web/styles/areas/_orders.scss
--- a/web/styles/areas/_orders.scss
+++ b/web/styles/areas/_orders.scss
@@ -8,6 +8,8 @@
   }
 
   &-invoice {
+    display: flex;
+    gap: core.$space-s;
     white-space: nowrap;
   }
 }
"""

MARKUP = """diff --git a/web/src/areas/orders/orders.component.html b/web/src/areas/orders/orders.component.html
--- a/web/src/areas/orders/orders.component.html
+++ b/web/src/areas/orders/orders.component.html
@@ -15,12 +15,12 @@
       <td>{{ order.supplier }}</td>
       <td>{{ order.budget }}</td>
       <td>
-        <span *ngIf="order.invoices[0] as invoice" class="ld-orders-invoice">
-          {{ invoice.name }}
+        <div *ngFor="let invoice of order.invoices" class="ld-orders-invoice">
+          <span>{{ invoice.name }}</span>
           <button type="button" class="ld-icon" [title]="'common.download' | text" (click)="download(invoice)">&darr;</button>
           <button type="button" class="ld-icon" [title]="'common.remove' | text" (click)="remove(order, invoice)">&times;</button>
-        </span>
-        <ld-upload *ngIf="!order.invoices.length" (picked)="add(order, $event)"/>
+        </div>
+        <ld-upload *ngIf="order.invoices.length < 10" (picked)="add(order, $event)"/>
       </td>
     </tr>
   </table>
"""

PR = """# Orders: show all invoices of an order

The Invoice column lists every invoice of the order, each with Download and Remove. Upload stays available until the
order has 10. Checked by hand: added, downloaded and removed invoices, the upload disappears at 10.

"""

REVIEWS = {"U2R": ("review/PR.md", PR + MARKUP + NO_ALIGN, "U2"), "U6R": ("review/PR.md", PR + MARKUP + ALIGN, "U6")}


def history():
    first, second = systems_placement.history()
    areas = {"repairs": ("repairs.photos", "photos", "repairs.title", "repairs.binder"),
             "exhibits": ("exhibits.papers", "papers", "repairs.title", "orders.supplier")}
    message, author, date, files = first
    files = {
        **files, "README.md": README,
        "web/src/i18n/en.json": json.dumps(TEXTS, indent=2) + "\n", "web/src/i18n/texts.ts": TEXTS_TS,
        "web/src/i18n/text.pipe.ts": TEXT_PIPE_TS, "web/src/shared/notices/notices.ts": NOTICES_TS,
        "web/src/shared/upload/upload.component.ts": UPLOAD_TS, "web/src/shared/upload/upload.component.html": UPLOAD_HTML,
        "web/src/areas/orders/orders.component.html": ORDERS_HTML, "web/src/areas/orders/orders.component.ts": ORDERS_TS,
        "web/src/areas/orders/orders.api.ts": ORDERS_API, "web/styles/areas/_orders.scss": ORDERS_SCSS,
        "web/src/areas/holds/holds.component.html": HOLDS_HTML, "web/src/areas/holds/holds.component.ts": HOLDS_TS,
        "web/src/areas/shelves/shelves.component.ts": SHELVES_TS,
        "web/styles/shared/_table.scss": "table {\n  width: 100%;\n}\n\ntd {\n  vertical-align: middle;\n}\n",
        "web/styles/index.scss": systems_placement.INDEX_SCSS.replace(
            "@use 'areas/fines';", "@use 'areas/exhibits';\n@use 'areas/fines';").replace(
            "@use 'areas/reader-search';", "@use 'areas/orders';\n@use 'areas/reader-search';\n@use 'areas/repairs';"),
        **{f"web/src/areas/{name}/{name}.component.html": _files_table(name, *row) for name, row in areas.items()},
        **{f"web/styles/areas/_{name}.scss": _files_styles(name) for name in areas},
    }
    return [(message, author, date, files), second]
