"""Real Chromium against a local fixture of the observed SolaX period fields.

No credentials, remote site, network service or equipment writes.
"""
import importlib.util
import json
import os
import shutil
import unittest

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
        labels = (charge.START, charge.END, charge.DISC_START, charge.DISC_END) + charge.SECOND_LABELS
        html = """<p>User Settings</p><p>test-sn</p><button>Chrg&amp;Dischrg Period</button>
        <div class='van-collapse-item__wrapper'><div class='van-collapse-item__content' id='fields'></div></div>
        <div id='loading' hidden>Loading</div><script>
        const labels = LABELS;
        for (const label of labels) {
          const row = document.createElement('div');
          row.innerHTML = '<div></div><input readonly><button>Save</button>';
          row.firstChild.textContent = label;
          const input = row.querySelector('input');
          input.value = localStorage.getItem(label) || '00:00';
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
            localStorage.setItem(label,input.value);loading.hidden=false;
            setTimeout(()=>loading.hidden=true,250);
          };
          fields.append(row);
        }
        const fn=document.createElement('div');
        fn.innerHTML='<div>Function</div><input readonly value="Enable">';fields.append(fn);
        </script>""".replace("LABELS", json.dumps(labels))
        self.context.route("https://period-fixture.test/**", lambda route: route.fulfill(body=html,content_type="text/html"))
        self.page.goto("https://period-fixture.test/")

    def test_second_period_persists_without_touching_first(self):
        charge.apply_period(self.page, "test-sn", "12:15", "13:45", "18:00", "20:30", 2)
        for label in (charge.START, charge.END, charge.DISC_START, charge.DISC_END):
            self.assertEqual(charge.field(self.page,label).get_by_role("textbox").input_value(),"00:00")
        for label,value in zip(charge.SECOND_LABELS,("12:15","13:45","18:00","20:30")):
            self.assertEqual(charge.field(self.page,label).get_by_role("textbox").input_value(),value)
        self.assertEqual(self.page.evaluate("localStorage.length"),4)

    def test_disabled_second_period_and_dry_run_never_write(self):
        charge.apply_period(self.page,"test-sn","01:00","02:00",period_number=2,dry_run=True)
        self.assertEqual(self.page.evaluate("localStorage.length"),0)
        charge.field(self.page,"Function").get_by_role("textbox").evaluate("e=>e.value='Disable'")
        with self.assertRaises(RuntimeError):
            charge.apply_period(self.page,"test-sn","01:00","02:00",period_number=2)
        self.assertEqual(self.page.evaluate("localStorage.length"),0)
