"""Real Chromium against a local fixture of the observed SolaX period fields.

No credentials, remote site, network service or equipment writes.
"""
import importlib.util
import json
import os
import shutil
import unittest
from unittest.mock import patch

from solax_optimizer import solax_charge as charge


@unittest.skipUnless(importlib.util.find_spec("playwright"), "Requires Playwright and Chromium")
class PeriodBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.playwright = sync_playwright().start()
        cls.addClassCleanup(cls.playwright.stop)
        path = os.environ.get("GORDPOOL_CHROMIUM_PATH") or shutil.which("chromium")
        options = {"headless": True}
        if path:
            options["executable_path"] = path
        cls.browser = cls.playwright.chromium.launch(**options)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.context = self.browser.new_context()
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()
        self.page.set_default_timeout(5000)
        labels = (charge.START, charge.END, charge.DISC_START, charge.DISC_END) + charge.SECOND_LABELS
        html = """<p>User Settings</p><p>test-sn</p><button>Chrg&amp;Dischrg Period</button>
        <div class='van-collapse-item__wrapper'><div class='van-collapse-item__content' id='fields'></div></div>
        <div id='loading' hidden>Loading</div><script>
        const labels = LABELS;
        function record(label,value) {
          const writes=JSON.parse(localStorage.getItem('writes')||'[]');
          writes.push({label,value,enabled:localStorage.getItem('Function')==='Enable'});
          localStorage.setItem('writes',JSON.stringify(writes));
        }
        function loadingCycle() {loading.hidden=false;setTimeout(()=>loading.hidden=true,250)}
        for (const label of labels) {
          const row = document.createElement('div');
          if (label.includes('Period 2')) row.dataset.second='1';
          row.innerHTML = '<div></div><input readonly><button>Save</button>';
          row.firstChild.textContent = label;
          const input = row.querySelector('input');
          const hydrate = () => {
            input.value = localStorage.getItem(label) || '00:00';
          };
          const delay = Number(localStorage.getItem('hydrateDelay') || 0);
          if (delay) setTimeout(hydrate, delay); else hydrate();
          input.onclick = () => {
            const picker = document.createElement('div'); picker.className='van-picker';
            let selected = input.value.split(':');
            for (let col=0; col<2; col++) {
              const column=document.createElement('div'); column.className='van-picker-column';
              for (let n=0; n<(col===0?24:60); n++) {
                const button=document.createElement('button'); const number=String(n).padStart(2,'0');
                button.textContent=number; button.onclick=()=>selected[col]=number; column.append(button);
              }
              picker.append(column);
            }
            const confirm=document.createElement('button'); confirm.textContent='Confirm';
            confirm.onclick=()=>{input.value=selected.join(':');picker.remove()};
            picker.append(confirm); document.body.append(picker);
          };
          row.querySelector('button').onclick=()=>{
            record(label,input.value);
            if (localStorage.getItem('rejectLabel')!==label) localStorage.setItem(label,input.value);
            loadingCycle();
          };
          fields.append(row);
        }
        const fn=document.createElement('div');
        fn.innerHTML='<div>Function</div><input id="functionInput" readonly><button>Save</button>';fields.append(fn);
        const functionInput=fn.querySelector('input');
        functionInput.value=localStorage.getItem('Function')||'Disable';
        function visibility() {
          document.querySelectorAll('[data-second]').forEach(row=>row.hidden=localStorage.getItem('Function')!=='Enable');
        }
        visibility();
        functionInput.onclick=()=>{
          const picker=document.createElement('div');picker.className='van-picker';
          const col=document.createElement('div');col.className='van-picker-column';
          let selected=functionInput.value;
          for (const value of ['Disable','Enable']) {
            const button=document.createElement('button');button.textContent=value;
            button.onclick=()=>selected=value;col.append(button);
          }
          picker.append(col);
          const confirm=document.createElement('button');confirm.textContent='Confirm';
          confirm.onclick=()=>{functionInput.value=selected;picker.remove()};
          picker.append(confirm);document.body.append(picker);
        };
        fn.querySelector('button').onclick=()=>{
          record('Function',functionInput.value);
          if (!(functionInput.value==='Enable' && localStorage.getItem('rejectEnable')))
            localStorage.setItem('Function',functionInput.value);
          loadingCycle();
        };
        if (localStorage.getItem('hangScript')) {
          const script = document.createElement('script');
          script.src = '/slow.js'; document.head.append(script);
        }
        </script>""".replace("LABELS", json.dumps(labels))
        self.context.route("https://period-fixture.test/**", lambda route: route.fulfill(body=html,content_type="text/html"))
        self.pending_scripts = []
        self.context.route("**/slow.js", lambda route: self.pending_scripts.append(route))
        self.addCleanup(self.finish_pending_scripts)
        self.page.goto("https://period-fixture.test/")

    def finish_pending_scripts(self):
        for route in self.pending_scripts:
            route.abort()

    def test_second_period_persists_without_touching_first(self):
        charge.apply_period(self.page, "test-sn", "12:15", "13:45", "18:00", "20:30", 2)
        for label in (charge.START, charge.END, charge.DISC_START, charge.DISC_END):
            self.assertEqual(charge.field(self.page,label).get_by_role("textbox").input_value(),"00:00")
        for label,value in zip(charge.SECOND_LABELS,("12:15","13:45","18:00","20:30")):
            self.assertEqual(charge.field(self.page,label).get_by_role("textbox").input_value(),value)
        self.assertTrue(charge.second_period_enabled(self.page))
        writes=self.page.evaluate("JSON.parse(localStorage.writes)")
        self.assertEqual((writes[0]['label'],writes[0]['value']),('Function','Enable'))
        self.assertEqual([w['label'] for w in writes[1:]],list(charge.SECOND_LABELS))
        self.assertTrue(all(w['enabled'] for w in writes[1:]))
        charge.apply_period(self.page,"test-sn","12:15","13:45","18:00","20:30",2)
        self.assertEqual(self.page.evaluate("JSON.parse(localStorage.writes)"),writes)

    def test_dry_run_never_writes_or_changes_function(self):
        charge.apply_period(self.page,"test-sn","01:00","02:00",period_number=2,dry_run=True)
        self.assertEqual(self.page.evaluate("localStorage.length"),0)
        self.assertFalse(charge.second_period_enabled(self.page))

    def test_no_second_window_clears_times_then_disables(self):
        self.page.evaluate("labels=>{localStorage.Function='Enable';for(const l of labels)localStorage.setItem(l,'03:00')}",list(charge.SECOND_LABELS))
        self.page.reload()
        charge.apply_period(self.page,"test-sn","00:00","00:00","00:00","00:00",2)
        self.assertFalse(charge.second_period_enabled(self.page))
        self.assertEqual(charge.second_period_values(self.page),("00:00",)*4)
        writes=self.page.evaluate("JSON.parse(localStorage.writes)")
        self.assertEqual((writes[-1]['label'],writes[-1]['value']),('Function','Disable'))
        self.assertEqual([w['label'] for w in writes[:-1]],list(charge.SECOND_LABELS))
        self.assertTrue(all(w['enabled'] for w in writes[:-1]))
        self.assertFalse(any(w['label']=='Function' and w['value']=='Enable' for w in writes))

    def test_rejected_time_save_stops_before_next_field(self):
        self.page.evaluate("label=>localStorage.rejectLabel=label",charge.SECOND_LABELS[0])
        with self.assertRaises(RuntimeError):
            charge.apply_period(self.page,"test-sn","01:00","02:00",period_number=2)
        writes=self.page.evaluate("JSON.parse(localStorage.writes)")
        self.assertEqual([w['label'] for w in writes],['Function',charge.SECOND_LABELS[0]])

    def test_rejected_function_enable_is_detected(self):
        self.page.evaluate("localStorage.rejectEnable='1'")
        with self.assertRaises(RuntimeError):
            charge.apply_period(self.page,"test-sn","01:00","02:00",period_number=2)
        self.assertFalse(charge.second_period_enabled(self.page))
        writes=self.page.evaluate("JSON.parse(localStorage.writes)")
        self.assertEqual([w['label'] for w in writes],['Function'])

    def test_save_verifies_even_when_unrelated_script_never_finishes(self):
        self.page.set_default_timeout(1200)
        self.page.evaluate("localStorage.hangScript='1'")
        charge.apply_period(self.page, "test-sn", "10:15", "00:00")
        self.assertEqual(self.page.evaluate("document.readyState"), "interactive")
        self.assertEqual(self.page.evaluate("JSON.parse(localStorage.writes)"),
                         [{"label": charge.START, "value": "10:15", "enabled": False}])

    def test_read_waits_for_times_after_the_form_is_visible(self):
        self.page.evaluate("localStorage.hydrateDelay='5500'")
        self.page.reload()
        self.assertEqual(charge.field(self.page, charge.START).get_by_role("textbox").input_value(), "")
        charge.apply_period(self.page, "test-sn", "10:15", "11:45", dry_run=True)
        self.assertIsNone(self.page.evaluate("localStorage.getItem('writes')"))

    def test_invalid_time_fails_closed_before_save(self):
        charge.field(self.page, charge.END).get_by_role("textbox").evaluate(
            "(input) => { input.value = '99:99'; }")
        with patch.object(charge, "SETTINGS_FIELD_TIMEOUT_MS", 350):
            with self.assertRaises(AssertionError):
                charge.apply_period(self.page, "test-sn", "10:15", "11:45")
        self.assertIsNone(self.page.evaluate("localStorage.getItem('writes')"))
