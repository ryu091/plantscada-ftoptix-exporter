"""Local project tab for the existing Plant SCADA browser."""
from collections import Counter
from concurrent.futures import CancelledError, ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
import os
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from OfflineOptix import export, field_type
from PlantScadaOffline import ROOT, URI, catalogue, choose_project, read_references


def load_project(project, references, encoding, uri, progress):
    progress('Reading project and included databases…')
    data = catalogue(project, encoding, progress)
    tags = data['tags']
    if not tags:
        raise ValueError('No active variable records were found.')
    capture, check = {}, None
    if references:
        check = read_references(tags, references, uri, capture,
                                (references / 'SHA256.json').is_file(), progress)
        if check['configured'] == len(check['missing']):
            raise ValueError('No matching cluster/tag names. Check the reference folder and browse URI.')
    else:
        counts = Counter(t['CLUSTER'] + '.' + t['NAME'] for t in tags)
        data['duplicates'] = {k for k, n in counts.items() if n > 1}
    progress('Preparing tag tree…')
    return data, check, capture


def preview(tag, check):
    key = tag['CLUSTER'] + '.' + tag['NAME']
    entries = check['observations'].get(key, {}) if check else {}
    stems = {stem for entry in entries.values() for stem in entry['identifiers']}
    types = {props['Field'] for entry in entries.values() for props in entry['identifiers'].values()
             if 'Field' in props}
    reasons = set()
    assigned = field_type(tag, next(iter(types)) if len(types) == 1 else None, reasons)
    if not tag['CLUSTER'] or not tag['NAME'] or (check and key in check['duplicates']):
        state = 'Excluded'
    elif not stems:
        state = 'Draft only'
    elif len(stems) > 1:
        state = 'Multiple IDs'
    elif not types:
        state = 'Candidate'
    elif reasons or None in types:
        state = 'Review type'
    else:
        state = 'Captured'
    return assigned, state, stems


def write_selection(destination, project, snapshot, tags, progress):
    data, check, capture = snapshot
    for name in data['projects']:
        if destination.resolve().is_relative_to((project.parent / name).resolve()):
            raise ValueError('Choose an output folder outside the source projects.')
    progress('Preparing export…')
    destination.mkdir(parents=True, exist_ok=True)
    final = destination / (project.name + '-' + datetime.now().strftime('%Y%m%d-%H%M%S-%f'))
    # Publish the whole set together. A stopped export never replaces an existing output.
    with TemporaryDirectory(dir=destination) as temp:
        staged = Path(temp) / 'result'
        staged.mkdir()
        profile = check or {'observations': {}, 'namespace_uri': URI,
                            'duplicates': data.get('duplicates', set())}
        summary = export(staged, project.name, tags, profile, capture, progress)
        progress('Finishing export…')
        staged.rename(final)
    return final, summary


class OfflineBrowser(ttk.Frame):
    def __init__(self, parent, hint):
        super().__init__(parent, padding=10)
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='OfflineProject')
        self.cancel = Event()
        self.busy = False
        self.snapshot = None
        self.output = None
        self.tags, self.groups, self.index = {}, {}, {}
        self.inputs = []
        self.project, self.references = tk.StringVar(), tk.StringVar()
        self.encoding, self.uri = tk.StringVar(value='ascii'), tk.StringVar(value=URI)
        self.status = tk.StringVar(value='Choose a project. Leave reference XML blank for a draft with placeholder IDs.')
        self.details = tk.StringVar()
        self.counter = tk.StringVar(value='0 tags selected')
        self.query = tk.StringVar()
        self.match_label = tk.StringVar()
        self.matches = []
        self.columnconfigure(0, weight=1)
        self.rowconfigure(3, weight=1)
        paths = ttk.Frame(self)
        paths.grid(row=0, column=0, sticky='ew')
        paths.columnconfigure(1, weight=1)
        for i, (label, var, tip) in enumerate((
                ('Project folder', self.project, 'Choose the project containing variable.DBF and include.DBF.'),
                ('Reference XML', self.references, 'Optional folder of saved NodeSets. Leave blank for an engineering draft.'))):
            hint(ttk.Label(paths, text=label), tip).grid(row=i, column=0, sticky='w', padx=(0, 8))
            entry = hint(ttk.Entry(paths, textvariable=var), tip)
            entry.grid(row=i, column=1, sticky='ew', pady=3)
            button = hint(ttk.Button(paths, text='Browse…', command=lambda v=var: self.choose(v)), tip)
            button.grid(row=i, column=2, padx=(6, 0))
            self.inputs.extend((entry, button))
        options = ttk.Frame(paths)
        options.grid(row=2, column=0, columnspan=3, sticky='ew', pady=3)
        for label, var, width, tip in (
                ('Encoding', self.encoding, 10, 'DBF encoding, for example ascii or cp1252.'),
                ('Browse URI', self.uri, 30, 'Reference namespace URI. Indexes are resolved separately for each file.')):
            hint(ttk.Label(options, text=label), tip).pack(side='left', padx=(0, 5))
            entry = hint(ttk.Entry(options, textvariable=var, width=width), tip)
            entry.pack(side='left', fill='x', expand=var is self.uri, padx=(0, 10))
            self.inputs.append(entry)
        load = hint(ttk.Button(options, text='Load Project', command=self.load),
                    'Read a fresh local snapshot. No OPC UA server connection is made.')
        load.pack(side='right')
        self.inputs.append(load)
        for value in (self.project, self.references, self.uri, self.encoding):
            value.trace_add('write', self.invalidate)

        tools = ttk.Frame(self)
        tools.grid(row=1, column=0, sticky='ew', pady=5)
        ttk.Label(tools, text='Find tag').pack(side='left')
        self.search = hint(ttk.Entry(tools, textvariable=self.query),
                           'Search names, device addresses, comments or captured IDs. Enter selects the next match.')
        self.search.pack(side='left', fill='x', expand=True, padx=6)
        ttk.Label(tools, textvariable=self.match_label, width=18).pack(side='left')
        self.query.trace_add('write', self.refresh_search)
        self.search.bind('<Return>', lambda e: self.find(1))
        self.search.bind('<Shift-Return>', lambda e: self.find(-1))
        self.search.bind('<Escape>', lambda e: self.query.set(''))
        for text, action in [('Previous', lambda: self.find(-1)), ('Next', lambda: self.find(1)),
                             ('Clear', lambda: self.query.set('')), ('Expand All', lambda: self.expand(True)),
                             ('Collapse All', lambda: self.expand(False))]:
            ttk.Button(tools, text=text, command=action).pack(side='left', padx=1)
        ttk.Label(self, textvariable=self.details, wraplength=890).grid(row=2, column=0, sticky='w', pady=3)
        panel = ttk.Frame(self)
        panel.grid(row=3, column=0, sticky='nsew')
        panel.rowconfigure(0, weight=1)
        panel.columnconfigure(0, weight=1)
        self.tree = tree = ttk.Treeview(panel, columns=('type', 'optix', 'state', 'device', 'address'),
                                        selectmode='extended')
        for col, label, width in [('#0', 'Cluster / equipment / tag', 270), ('type', 'Configured', 85),
                                  ('optix', 'Optix type', 85), ('state', 'Field mapping', 112),
                                  ('device', 'I/O device', 95), ('address', 'Address', 220)]:
            tree.heading(col, text=label)
            tree.column(col, width=width, minwidth=65)
        tree.grid(row=0, column=0, sticky='nsew')
        for orient, command, row, col, sticky in [('vertical', tree.yview, 0, 1, 'ns'),
                                                  ('horizontal', tree.xview, 1, 0, 'ew')]:
            bar = ttk.Scrollbar(panel, orient=orient, command=command)
            bar.grid(row=row, column=col, sticky=sticky)
            tree.configure(**{('y' if row == 0 else 'x') + 'scrollcommand': bar.set})
        tree.tag_configure('review', foreground='#965000')
        tree.bind('<<TreeviewSelect>>', self.controls)
        tree.bind('<Button-3>', self.context)
        tree.bind('<Double-1>', lambda e: self.inspect_tag(tree.identify_row(e.y)))
        hint(tree, 'Double-click a tag for scales and IDs. Ctrl or Shift selects multiple rows. Right-click to export.')
        actions = ttk.Frame(self)
        actions.grid(row=4, column=0, sticky='ew', pady=6)
        ttk.Label(actions, textvariable=self.counter).pack(side='left')
        self.selected_button = ttk.Button(actions, text='Export Selected XML…', command=self.save)
        self.all_button = ttk.Button(actions, text='Export All XML…', command=lambda: self.save(True))
        self.results_button = ttk.Button(actions, text='Open Results', command=self.open_results)
        for button in (self.results_button, self.all_button, self.selected_button):
            button.pack(side='right', padx=3)
        footer = ttk.Frame(self)
        footer.grid(row=5, column=0, sticky='ew')
        self.stop_button = ttk.Button(footer, text='Stop', command=self.stop)
        self.stop_button.pack(side='right')
        self.elapsed = ttk.Label(footer, width=12)
        self.elapsed.pack(side='right')
        self.bar = ttk.Progressbar(footer, mode='indeterminate', length=95)
        self.bar.pack(side='right', padx=6)
        ttk.Label(footer, textvariable=self.status, wraplength=470).pack(side='left')
        self.controls()

    def choose(self, var):
        if var is self.project:
            folder = choose_project(self, var.get())
        else:
            folder = filedialog.askdirectory(parent=self, mustexist=True, title='Select matching NodeSet folder')
        if folder:
            var.set(folder)
            if var is self.project:
                refs = ROOT / 'references' / Path(folder).name
                self.references.set(str(refs) if refs.is_dir() else '')

    def invalidate(self, *_):
        if self.snapshot is not None:
            self.snapshot = None
            self.tree.delete(*self.tree.get_children())
            self.tags.clear()
            self.groups.clear()
            self.index.clear()
            self.query.set('')
            self.details.set('')
            self.status.set('Settings changed. Load the project again.')
            self.controls()

    def focus_search(self):
        self.search.focus_set()
        self.search.selection_range(0, 'end')
        return 'break'

    def refresh_search(self, *_):
        needle = self.query.get().strip().casefold()
        self.matches = [i for i, text in self.index.items() if needle in text] if needle else []
        self.position = None
        self.match_label.set(f'{len(self.matches):,} matches' if needle else '')

    def find(self, step):
        if not self.matches:
            return
        if self.position is None:
            self.position = 0 if step > 0 else len(self.matches) - 1
        else:
            self.position = (self.position + step) % len(self.matches)
        row = self.matches[self.position]
        self.tree.see(row)
        self.tree.focus(row)
        self.tree.selection_set(row)
        self.match_label.set(f'{self.position + 1:,} of {len(self.matches):,}')

    def expand(self, opened):
        for row in self.groups:
            self.tree.item(row, open=opened)

    def selection(self):
        ids = set()
        for item in self.tree.selection():
            ids.update(self.groups.get(item, (item,)))
        return [tag for item, tag in self.tags.items() if item in ids]

    def controls(self, event=None):
        count = len(self.selection())
        self.counter.set(f"{count:,} {'tag' if count == 1 else 'tags'} selected")
        for widget, enabled in ((self.selected_button, count and not self.busy),
                                (self.all_button, self.tags and not self.busy),
                                (self.stop_button, self.busy and not self.cancel.is_set()),
                                (self.results_button, self.output)):
            widget.state(['!disabled' if enabled else 'disabled'])

    def inspect_tag(self, item):
        if item not in self.tags:
            return
        tag = self.tags[item]
        check = self.snapshot[1]
        key = tag['CLUSTER'] + '.' + tag['NAME']
        lines = [f"{tag['project']} · variable.DBF record {tag['record']}", key,
                 tag.get('COMMENT', ''), f"{tag['UNIT']} · {tag['ADDR']}",
                 f"Configured {tag['TYPE']} · Optix {self.tree.set(item, 'optix')}",
                 f"Raw range  {tag.get('RAW_ZERO') or '—'} to {tag.get('RAW_FULL') or '—'}",
                 f"Engineering range  {tag.get('ENG_ZERO') or '—'} to {tag.get('ENG_FULL') or '—'} {tag.get('ENG_UNITS', '')}",
                 self.tree.set(item, 'state')]
        if check:
            for source, entry in check['observations'].get(key, {}).items():
                lines.extend(('', source))
                for stem, props in entry['identifiers'].items():
                    lines.append(stem + ('.Field' if 'Field' in props else ' (no Field captured)'))
        messagebox.showinfo('Offline tag details', '\n'.join(lines), parent=self)

    def expand_selected(self):
        for row in self.tree.selection():
            if row in self.groups:
                self.tree.item(row, open=True)
                for child in self.tree.get_children(row):
                    if child in self.groups:
                        self.tree.item(child, open=True)

    def context(self, event):
        row = self.tree.identify_row(event.y)
        if not row or self.busy:
            return
        if row not in self.tree.selection():
            self.tree.selection_set(row)
        menu = tk.Menu(self, tearoff=False)
        if row in self.tags:
            menu.add_command(label='Tag details…', command=lambda: self.inspect_tag(row))
        else:
            menu.add_command(label='Expand Selected', command=self.expand_selected)
        menu.add_command(label='Export selected to Optix XML…', command=self.save)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def load(self):
        if self.busy:
            return
        if not self.project.get().strip():
            self.status.set('Choose a project folder first.')
            return
        project = Path(self.project.get().strip()).resolve()
        refs = self.references.get().strip()
        encoding, uri = self.encoding.get().strip(), self.uri.get().strip()
        self.invalidate()
        self.run(lambda notify: load_project(project, Path(refs) if refs else None, encoding, uri, notify),
                 self.populate)

    def populate(self, snapshot):
        data, check, _ = self.snapshot = snapshot
        folders = {}
        for tag in data['tags']:
            parent = ''
            path = ()
            ancestors = []
            for label in (tag['CLUSTER'] or '(Missing cluster)', tag['EQUIP'] or '(No equipment)'):
                path += (label,)
                if path not in folders:
                    parent = folders[path] = self.tree.insert(parent, 'end', text=label, open=len(path) == 1)
                    self.groups[parent] = []
                else:
                    parent = folders[path]
                ancestors.append(parent)
            assigned, state, stems = preview(tag, check)
            if tag['CLUSTER'] + '.' + tag['NAME'] in data.get('duplicates', ()):
                state = 'Excluded'
            row = self.tree.insert(parent, 'end', text=tag['NAME'] or '(Missing name)',
                                   values=(tag['TYPE'], assigned, state, tag['UNIT'], tag['ADDR']),
                                   tags=() if state == 'Captured' else ('review',))
            for ancestor in ancestors:
                self.groups[ancestor].append(row)
            self.tags[row] = tag
            self.index[row] = '\n'.join([tag[k] for k in ('CLUSTER', 'EQUIP', 'NAME', 'UNIT', 'ADDR')]
                                        + [tag.get('COMMENT', ''), *stems]).casefold()
        self.refresh_search()
        summary = f"{len(self.tags):,} tags · Projects: {len(data['projects'])} · Warnings: {len(data['issues'])}"
        if check:
            summary += (f" · {len(check['sources'])} XML files · {len(check['missing'])} unmatched tags"
                        f" · {len(check['multiple_prefixes'])} multiple IDs")
        else:
            summary += ' · Draft only — no captured addresses'
        self.details.set(summary)
        self.status.set(data['issues'][0] if data['issues'] else 'Select tags or folders, or export the whole project.')
        self.controls()

    def save(self, everything=False):
        if self.busy or not self.snapshot:
            return
        tags = list(self.tags.values()) if everything else self.selection()
        if not tags:
            return
        destination = filedialog.askdirectory(parent=self, title='Save a new timestamped Optix export folder in…',
                                               mustexist=True, initialdir=str(ROOT / 'offline-results'))
        if not destination:
            return
        project, snapshot = Path(self.project.get().strip()).resolve(), self.snapshot
        self.output = None
        self.run(lambda notify: write_selection(Path(destination), project, snapshot, tags, notify), self.saved)

    def saved(self, result):
        self.output, summary = result
        self.status.set(f"Saved {summary['captured_variables']:,} captured variables · "
                        f"{summary['review_fields']:,} inferred Fields · {summary['placeholders']:,} draft tags · "
                        f"{summary['excluded']:,} excluded · {summary['review_rows']:,} CSV rows")
        self.controls()
        if summary['excluded'] or summary['review_fields'] or summary['placeholders']:
            messagebox.showwarning('Review offline export', self.status.get() +
                '\n\nFilter DataType_Review.csv by InferredField = Yes to verify reconstructed '
                'addresses in Optix.xml. EngineeringDraft.xml, if present, uses placeholders.'
                f'\n\n{self.output}', parent=self)
        self.open_results()

    def open_results(self):
        try:
            os.startfile(self.output)
        except OSError as exc:
            messagebox.showerror('Open results', str(exc), parent=self)

    def run(self, work, success):
        self.busy = True
        self.cancel.clear()
        self.message = 'Starting…'
        for widget in self.inputs:
            widget.state(['disabled'])
        self.controls()
        self.bar.start(15)
        start = monotonic()

        def notify(text):
            if self.cancel.is_set():
                raise CancelledError
            self.message = text

        task = self.pool.submit(work, notify)

        def poll():
            self.elapsed.configure(text=f'{monotonic() - start:.1f} s')
            if not task.done():
                self.status.set('Stopping…' if self.cancel.is_set() else self.message)
                self.after(100, poll)
                return
            self.busy = False
            self.bar.stop()
            for widget in self.inputs:
                widget.state(['!disabled'])
            try:
                success(task.result())
            except CancelledError:
                self.status.set('Stopped.')
            except Exception as exc:
                self.status.set('Operation failed. Check the selected folders.')
                messagebox.showerror('Offline Plant SCADA', str(exc), parent=self)
            finally:
                self.controls()

        poll()

    def stop(self):
        self.cancel.set()
        self.controls()

    def shutdown(self):
        self.cancel.set()
        self.pool.shutdown(wait=False, cancel_futures=True)
