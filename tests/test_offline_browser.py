from concurrent.futures import CancelledError
from pathlib import Path
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from OfflineBrowser import write_selection
from PlantScadaOffline import NS, choose_project
from TagBrowser import TagBrowser


class OfflineBrowserTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / 'Plant'
        self.project.mkdir()
        self.tags = [dict(project='Plant', record=i, CLUSTER=cluster, EQUIP='Motor',
                          NAME=name, TYPE='DIGITAL', UNIT='Unit', ADDR='Address' + str(i))
                     for i, (cluster, name) in enumerate([('North', 'Run'), ('North', 'Stop'),
                                                         ('South', 'Run')], 1)]
        self.data = dict(tags=self.tags, projects={'Plant': {}}, issues=[])
        self.snapshot = (self.data, None, {})

    @patch('tkinter.filedialog.askdirectory', return_value='')
    def test_project_picker_defaults(self, dialog):
        with patch.dict('os.environ', {'ProgramData': str(self.root)}):
            choose_project(None)
            self.assertNotIn('initialdir', dialog.call_args.kwargs)
            for version in ('2020 R2', '2023 R1', '2023 R2'):
                installed = self.root / ('AVEVA Plant SCADA ' + version) / 'User'
                installed.mkdir(parents=True)
            choose_project(None)
            self.assertEqual(dialog.call_args.kwargs['initialdir'], str(installed))
            (self.project / 'variable.DBF').touch()
            choose_project(None, str(self.project))
            self.assertEqual(dialog.call_args.kwargs['initialdir'], str(self.root))

    def test_selected_draft_and_cancel(self):
        dest = self.root / 'output'
        folder, summary = write_selection(dest, self.project, self.snapshot, self.tags[:1], lambda _: None)
        self.assertEqual(summary['placeholders'], 1)
        draft = ET.parse(folder / 'EngineeringDraft.xml')
        self.assertEqual(len(draft.findall(NS+'UAVariable')), 1)

        def cancel(text):
            if text.startswith('Finishing'):
                raise CancelledError

        with self.assertRaises(CancelledError):
            write_selection(dest, self.project, self.snapshot, self.tags, cancel)
        self.assertEqual(list(dest.iterdir()), [folder])
        with self.assertRaises(ValueError):
            write_selection(self.project, self.project, self.snapshot, self.tags, cancel)

    @patch('asyncua.Client.__init__', side_effect=AssertionError('unexpected client'))
    def test_tabs_search_and_folder_overlap(self, client):
        try:
            window = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        window.withdraw()
        app = TagBrowser(window, 'opc.tcp://localhost:4840')
        try:
            live = app.tree.insert('', 'end', text='Live row')
            app.tree.selection_set(live)
            panel = app.offline
            app.sources.select(panel)
            panel.populate(self.snapshot)
            panel.query.set('aDDress1')
            panel.find(1)
            self.assertEqual(panel.selection(), self.tags[:1])
            row = panel.tree.focus()
            folder = panel.tree.parent(row)
            panel.tree.selection_set(folder, row)
            self.assertEqual(panel.selection(), self.tags[:2])
            panel.expand(False)
            panel.expand_selected()
            self.assertTrue(panel.tree.item(folder, 'open'))
            panel.project.set('Another project')
            self.assertFalse(panel.tags)
            self.assertTrue(panel.all_button.instate(['disabled']))
            app.sources.select(0)
            self.assertEqual(app.tree.selection(), (live,))
            self.assertEqual(app.endpoint.get(), 'opc.tcp://localhost:4840')
            client.assert_not_called()
        finally:
            app.close()
            app.cleanup()
